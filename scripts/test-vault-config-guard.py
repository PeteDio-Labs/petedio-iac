#!/usr/bin/env python3
"""Run: python3 scripts/test-vault-config-guard.py"""
import importlib.util, io, json, os, tempfile, unittest, contextlib
spec = importlib.util.spec_from_file_location("g", os.path.join(os.path.dirname(__file__), "vault-config-guard.py"))
g = importlib.util.module_from_spec(spec); spec.loader.exec_module(g)


def rc(addr, typ, actions, after=None, before=None):
    return {"address": addr, "type": typ, "change": {"actions": actions, "before": before, "after": after, "after_sensitive": {}}}


CONF = {"provider_config": {"vault": {"name": "vault", "full_name": "registry.terraform.io/hashicorp/vault"}},
        "root_module": {"resources": [{"address": "vault_policy.n", "mode": "managed", "type": "vault_policy", "provider_config_key": "vault"}]}}


def run(changes, extra=(), conf=CONF):
    f = tempfile.NamedTemporaryFile("w", suffix=".json", delete=False)
    plan = {"resource_changes": changes}
    if conf is not None:
        plan["configuration"] = conf
    json.dump(plan, f); f.close()
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        code = g.main([f.name, *extra])
    return code, buf.getvalue()


SUB = "repo:PeteDio-Labs/petedio-iac:ref:refs/heads/main"
IAC = "PeteDio-Labs/petedio-iac"
WF = {"repository": IAC, "ref": "refs/heads/main", "workflow_ref": IAC + "/.github/workflows/deploy-x.yml@refs/heads/main"}
ROLE = {"role_name": "plane-ci", "backend": "jwt-github", "role_type": "jwt", "user_claim": "actor",
        "bound_audiences": ["https://github.com/PeteDio-Labs"], "bound_claims": {"sub": SUB}, "token_policies": ["plane-ci"],
        "bound_claims_type": "string", "token_ttl": 600, "token_max_ttl": 600}
DEPLOY = {**ROLE, "role_name": "deploy-x", "token_policies": ["deploy-x"], "bound_claims": WF}
# The fixture policy deploy-n has one row, as a real policy has. No rule grants a read without one.
g.KV_READS["deploy-n"] = {"services/n", "services/n/child", "db/n"}
g.SSH_SIGNERS_OWN.add("deploy-n")
SSH = {"backend": "ssh-client-signer", "key_type": "ca", "allow_user_certificates": True, "allow_user_key_ids": False,
       "default_critical_options": {"source-address": "192.168.50.232/32,192.168.50.233/32"},
       "allowed_critical_options": "petedio-no-overrides", "allowed_extensions": "", "ttl": "1800", "max_ttl": "1800"}

KV = "kv/"  # split from the path so secrets-register sees no kv reference


def stanza(path, caps='"read"'):
    return 'path "%s" {\n  capabilities = [%s]\n}\n' % (path, caps)


def pol(text, name="deploy-n", action="create"):
    return run([rc("vault_policy.n", "vault_policy", [action], {"name": name, "policy": text})])[0]


def role(after, before=None):
    return run([rc("vault_jwt_auth_backend_role.n", "vault_jwt_auth_backend_role", ["update" if before else "create"], after, before)])[0]


OK = stanza(KV + "data/services/n")


class T(unittest.TestCase):
    def test_sub_claim_update_allowed(self):
        code, out = run([rc("vault_jwt_auth_backend_role.plane_ci", "vault_jwt_auth_backend_role", ["update"],
                            {**ROLE, "bound_claims": {"sub": SUB + ",repo:PeteDio-Labs/petedio-vault:ref:refs/heads/main"}}, {**ROLE})])
        self.assertEqual(code, 0, out); self.assertIn("+ bound_claims.sub: repo:PeteDio-Labs/petedio-vault:ref:refs/heads/main", out)
        self.assertIn("examined 1 resource changes", out)

    def test_delete_refused(self):
        self.assertEqual(run([rc("vault_policy.a", "vault_policy", ["delete"])])[0], 1)
        self.assertEqual(run([rc("vault_policy.a", "vault_policy", ["delete", "create"], {"policy": ""})])[0], 1)

    def test_protected_and_unknown_type_refused(self):
        self.assertEqual(run([rc("vault_policy.vault_config_apply", "vault_policy", ["update"], {"name": "deploy-n", "policy": OK})])[0], 1)
        self.assertEqual(run([rc("vault_policy.breakglass_247", "vault_policy", ["update"], {"name": "deploy-n", "policy": OK})])[0], 1)
        self.assertEqual(run([rc("vault_mount.kv", "vault_mount", ["update"], {})])[0], 1)
        self.assertEqual(run([rc("vault_audit.file", "vault_audit", ["create"], {})])[0], 1)

    def test_the_fixture_policy_passes(self):
        # Every refusal below is measured against this: the same policy, one thing changed.
        self.assertEqual(pol(OK), 0)
        self.assertEqual(pol("# a comment\n" + OK + "// another\n"), 0)
        self.assertEqual(pol(OK + '# path "sys/x" {}\n'), 0)
        self.assertEqual(pol(stanza(KV + "data/services/n", '"read", "list",')), 0)

    def test_policy_content(self):
        for path, caps in (("sys/policies/acl/x", '"update"'), ("sys/policies/acl/*", '"update"'), (KV + "data/*", '"read"'),
                           ("auth/token/create", '"update"'), ("identity/entity", '"read"'),
                           ("cubbyhole/x", '"read"'), ("database/creds/x", '"read"'), ("transit/keys/x", '"read"')):
            self.assertEqual(pol(stanza(path, caps)), 1, path)
        for caps in ('"read","sudo"', '"read","update"', '"delete"', '"create"', '"patch"', '"read","bogus"', ''):
            self.assertEqual(pol(stanza(KV + "data/services/n", caps)), 1, caps)
        self.assertEqual(pol(""), 0)   # no stanza grants nothing

    def test_privileged_policy_update_refused(self):
        self.assertEqual(pol(OK, name="ci-read", action="update"), 1)

    def test_policy_name_must_be_writable_by_the_apply_token(self):
        for name in ("foo", "", None, "deploy-", "Deploy-x", "plane-ci2", "media-dash-cd"):
            self.assertEqual(pol("", name=name, action="update"), 1, name)
        for name in ("deploy-pete-bot", "plane-ci", "secrets-register", "pete-bot-cd"):
            self.assertEqual(pol("", name=name, action="update"), 0, name)

    def test_name_with_a_trailing_newline_is_refused(self):
        # `$` matches before a final newline, so a padded name passed the name rule and missed its pin.
        for name in ("pete-bot-cd\n", "deploy-terraform-plan\n", "deploy-n\n", "plane-ci\n"):
            self.assertEqual(pol(stanza(KV + "data/services/plane"), name=name, action="update"), 1, repr(name))
        self.assertEqual(role({**DEPLOY, "role_name": "deploy-x\n"}), 1)
        self.assertEqual(role({**DEPLOY, "token_policies": ["deploy-x\n"]}), 1)

    # --- the parser: one grammar, and nothing outside it -------------------------------------
    def test_grammar_refuses_what_it_does_not_read(self):
        inner = KV + "data/services/n"
        for text in (
            'path "%s" {\n  capabilities = ["read"]\n  allowed_parameters = {"a" = []}\n}' % inner,
            # a nested map before the list: a search for the first closing brace stopped short of it
            'path "%s" {\n  allowed_parameters = {"read" = []}\n  capabilities = ["create", "update", "delete"]\n}' % inner,
            'path "%s" {\n  capabilities = ["read"]\n  capabilities = ["update"]\n}' % inner,
            'path "%s" {\n  min_wrapping_ttl = "1s"\n  capabilities = ["read"]\n}' % inner,
            OK + "/* block\n# */\n" + stanza("sys/policies/acl/x", '"update", "sudo"'),
            OK + "/* block */\n",
            OK + 'path "%s2" { capabilities = ["read"] } extra' % inner,
            OK + 'path "%s2" {\n  capabilities = ["read"] # trailing\n}' % inner,
            'path "%s" {\n  capabilities = <<EOT\n["read"]\nEOT\n}' % inner,
            OK.replace('"', "'"),
            'path "%s" {\n  capabilities = ["read"]\n' % inner,                 # unclosed
            'path "%s" "x" {\n  capabilities = ["read"]\n}' % inner,
            '"path" "%s" {\n  capabilities = ["read"]\n}' % inner,
            'path "%s" {\n  capabilities = "read"\n}' % inner,
            'path = "%s"\n' % inner,
            '{"path": {"%s": {"capabilities": ["read"]}}}' % inner,
            ' \n{"path": {}}',
            OK + OK,                                                             # the same path twice
            OK + stanza(inner, '"update"'),
        ):
            self.assertEqual(pol(text), 1, text)

    def test_grammar_refuses_odd_characters_and_line_breaks(self):
        hidden = stanza("sys/policies/acl/x", '"update"').replace("\n", " ")
        for sep in ("\r", "\x0b", "\x0c", "\x1c", "\x85", "\u2028", "\u2029", "\x00", "\u00a0"):
            # Python's splitlines() breaks on these and Vault's parser does not, or the reverse.
            self.assertEqual(pol(OK + "#" + sep + hidden + "\n"), 1, repr(sep))
            self.assertEqual(pol(OK.replace(" {", sep + "{")), 1, repr(sep))
        self.assertEqual(pol(OK + "# caf\u00e9\n"), 1)       # even in a comment: one rule, no exceptions

    def test_paths_with_wildcards_escapes_and_odd_forms(self):
        for path in ("ssh-*/sign/lab-runner", "s*/sign/lab-runner", "+/sign/lab-runner", "/ssh-client-signer/sign/deploy-n",
                     "ssh-client-signer/+/lab-runner", "kv/+/x", "*/sign/x", "*", "+", KV + "data/services/*",
                     KV + "data/services/n*", KV + "data/services/n/*", KV + "data/services/+", "/" + KV + "data/services/n",
                     KV + "data//services/n", KV + "data/services/../admin/x", KV + "data/services/n/", KV + "data/services/n ",
                     "\\u0073ys/policies/acl/x", KV + "data/${x}", KV + "data/%{x}", "sy\u0455/x", KV + "data/services/N", ""):
            self.assertEqual(pol(stanza(path)), 1, path)

    def test_unknown_values_refused(self):
        c = rc("vault_policy.n", "vault_policy", ["create"], {"name": "deploy-n"})
        c["change"]["after_unknown"] = {"policy": True}
        self.assertEqual(run([c])[0], 1)
        r = rc("vault_jwt_auth_backend_role.n", "vault_jwt_auth_backend_role", ["create"], DEPLOY)
        r["change"]["after_unknown"] = {"bound_claims": {"sub": True}}
        self.assertEqual(run([r])[0], 1)
        r["change"]["after_unknown"] = {"token_period": True}
        self.assertEqual(run([r])[0], 1)

    # --- what a policy may read ---------------------------------------------------------------
    def test_policy_reads_only_what_its_row_lists(self):
        def reads(name, path, caps='"read"'):
            return pol(stanza(KV + path, caps), name=name)
        for name, path in (("deploy-n", "data/services/n"), ("deploy-n", "metadata/services/n"), ("deploy-n", "data/db/n"),
                           ("deploy-n", "data/services/n/child"), ("plane-ci", "data/services/plane"),
                           ("secrets-register", "data/services/secrets-register"),
                           ("deploy-codex-248", "data/services/pete-bot"), ("deploy-plane", "data/services/plane-tom"),
                           ("deploy-plane", "data/db/plane"), ("deploy-aws-apply", "data/services/aws-ci/authentik-apply"),
                           ("deploy-lab-watchdog", "data/services/aws-watchdog"),
                           ("deploy-lab-watchdog", "metadata/services/aws-watchdog")):
            self.assertEqual(reads(name, path), 0, (name, path))
        for name, path in (("deploy-n", "data/services/plane"), ("deploy-n", "data/services/pete-bot"),
                           ("deploy-n", "data/services/n-other"), ("deploy-n", "data/services/n/other"),
                           ("deploy-n", "data/db/plane"), ("deploy-n", "data/admin/postgres"), ("deploy-n", "data/admin/root-token"),
                           ("deploy-n", "data/iac/lxc-ssh"), ("deploy-n", "data/iac/proxmox"), ("deploy-n", "metadata/admin/x"),
                           ("deploy-n", "data/x"), ("deploy-n", "data/services"), ("deploy-n", "data/callers/edge/muse"),
                           ("deploy-plane", "data/db/plane-tom"), ("deploy-aws-plan", "data/services/aws-ci/authentik-apply"),
                           ("deploy-aws-plan", "data/services/aws-ci"), ("deploy-codex-248", "data/services/pete-bot/child")):
            self.assertEqual(reads(name, path), 1, (name, path))
        self.assertEqual(reads("deploy-n", "data/services/n", '"read","update"'), 1)

    def test_a_name_alone_earns_no_read(self):
        # A policy name is free to choose, so no rule may turn one into a grant. Each of these
        # names matches a real service, and each has no row.
        for service in ("pete-bot", "llm-gateway", "lab-agent-pve", "secrets-register", "authentik", "postgres",
                        "failover-dns", "keys-cloudflare", "aws-watchdog", "cloudflare-logs", "aws-ci", "x"):
            for name in ("deploy-" + service, "deploy-x"):
                for path in ("data/services/" + service, "metadata/services/" + service, "data/db/" + service,
                             "data/services/%s/child" % service):
                    self.assertEqual(pol(stanza(KV + path), name=name), 1, (name, path))

    def test_policy_signs_only_its_own_role(self):
        sign = "ssh-client-signer/sign/"
        self.assertEqual(pol(stanza(sign + "deploy-n", '"update"')), 0)
        for path in (sign + "lab-runner", sign + "deploy-x", sign + "pedro", sign + "*", "ssh-client-signer/roles/deploy-n",
                     "ssh-client-signer/config/ca", sign + "deploy-n/x", "ssh-host-signer/sign/deploy-n"):
            self.assertEqual(pol(stanza(path, '"update"')), 1, path)
        for caps in ('"update","sudo"', '"create","update"', '"read"', '"update","delete"'):
            self.assertEqual(pol(stanza(sign + "deploy-n", caps)), 1, caps)
        self.assertEqual(pol(stanza(sign + "plane-ci", '"update"'), name="plane-ci"), 1)
        # A name alone earns no signing grant: an SSH role of that name may already open a host.
        for name in ("deploy-pete-bot", "deploy-x", "deploy-search"):
            self.assertEqual(pol(stanza(sign + name, '"update"'), name=name), 1, name)

    def test_pinned_policy_may_not_widen(self):
        def pinned(name, *paths):
            return pol("".join(stanza(p) for p in paths), name=name)
        ok = [KV + "data/iac/minio", KV + "data/admin/postgres"]
        self.assertEqual(pinned("deploy-terraform-plan", *ok), 0)
        self.assertEqual(pinned("deploy-terraform-plan", *ok, KV + "data/iac/lxc-ssh"), 1)   # not in the pinned set
        self.assertEqual(pinned("deploy-other", *ok), 1)                                      # only the pinned name
        self.assertEqual(pinned("deploy-terraform-plan", KV + "data/admin/*"), 1)
        ok = [KV + "data/services/staging-app", KV + "data/callers/edge/staging"]
        self.assertEqual(pinned("deploy-staging-249", *ok), 0)
        self.assertEqual(pinned("deploy-staging-249", *ok, KV + "data/callers/edge/muse"), 1)
        self.assertEqual(pinned("deploy-staging-249", KV + "data/callers/edge/*"), 1)
        self.assertEqual(pinned("deploy-other", KV + "data/callers/edge/staging"), 1)

    def test_internal_key_is_pinned_per_policy(self):
        def reads(name, path, caps='"read"'):
            return pol(stanza(path, caps), name=name)
        key = KV + "data/callers/internal/llm-gateway-shared"
        self.assertEqual(reads("pete-bot-cd", key), 0)
        self.assertEqual(reads("pete-bot-cd", KV + "metadata/callers/internal/llm-gateway-shared", '"read","list"'), 0)
        self.assertEqual(reads("deploy-x", key), 1)                                      # no row for deploy-x
        self.assertEqual(reads("plane-ci", key), 1)
        self.assertEqual(reads("pete-bot-cd", KV + "data/callers/internal/other-key"), 1)   # not its key
        for bad in ("*", "", "a/b", "Bad", "-ab", "llm-gateway-shared/x"):
            self.assertEqual(reads("pete-bot-cd", KV + "data/callers/internal/" + bad), 1, bad)
        self.assertEqual(reads("pete-bot-cd", KV + "data/callers/internal"), 1)
        self.assertEqual(reads("pete-bot-cd", key, '"read","update"'), 1)
        g.INTERNAL_READS["deploy-two"] = {"a1", "b1"}          # a row may not list two keys either
        try:
            two = "".join(stanza(KV + "data/callers/internal/" + k) for k in ("a1", "b1"))
            self.assertEqual(pol(two, name="deploy-two"), 1)
        finally:
            del g.INTERNAL_READS["deploy-two"]

    def test_pinned_cd_policy(self):
        def cd(*paths, name="pete-bot-cd", caps='"read"'):
            return pol("".join(stanza(x, caps) for x in paths), name=name, action="update")
        self.assertEqual(cd(KV + "data/services/pete-bot", KV + "data/services/llm-gateway"), 0)
        self.assertEqual(cd(KV + "data/services/llm-gateway-coder"), 0)                       # the coder bearer, its own path (PET-1082)
        self.assertEqual(cd(KV + "data/services/llm-gateway-coder", caps='"read","update"'), 1)  # read only
        self.assertEqual(cd(KV + "data/services/llm-gateway-mcp-lab"), 0)                      # the lab MCP's door bearer (PET-1077)
        self.assertEqual(cd(KV + "data/services/llm-gateway-mcp-lab", caps='"read","update"'), 1)  # read only
        self.assertEqual(cd("ssh-client-signer/sign/deploy-pete-bot", caps='"update"'), 0)
        self.assertEqual(cd(KV + "data/services/synapse-bot"), 0)                            # the Synapse bot token (CHG-0014)
        self.assertEqual(cd(KV + "data/services/synapse-bot", caps='"read","update"'), 1)  # read only
        self.assertEqual(cd("ssh-client-signer/sign/deploy-pete-bot", caps='"update","sudo"'), 1)
        self.assertEqual(cd(KV + "data/services/plane"), 1)                                  # another service's secret
        self.assertEqual(cd(KV + "data/services/pete-bot-new"), 1)                           # not in the set
        self.assertEqual(cd(KV + "data/services/pete-bot-cd"), 1)                            # the own-name rule does not apply
        self.assertEqual(cd("ssh-client-signer/sign/deploy-plane", caps='"update"'), 1)
        self.assertEqual(cd(KV + "data/services/pete-bot", caps='"read","update"'), 1)
        self.assertEqual(cd(KV + "data/services/pete-bot", name="media-dash-cd"), 1)         # not writable by the apply token

    def test_the_diff_shows_every_stanza_the_rules_read(self):
        before = stanza(KV + "data/services/n")
        after = before + stanza(KV + "metadata/services/n", '"list"')
        code, out = run([rc("vault_policy.n", "vault_policy", ["update"], {"name": "deploy-n", "policy": after},
                            {"name": "deploy-n", "policy": before})])
        self.assertEqual(code, 0, out)
        self.assertIn("policy path " + KV + "metadata/services/n: - -> list", out)
        self.assertNotIn("policy path " + KV + "data/services/n:", out)
        # Text already in Vault that is outside the grammar: the diff says so and lists everything.
        code, out = run([rc("vault_policy.n", "vault_policy", ["update"], {"name": "deploy-n", "policy": after},
                            {"name": "deploy-n", "policy": before + "/* x */"})])
        self.assertEqual(code, 0, out)
        self.assertIn("outside the guard's grammar", out); self.assertIn("policy path " + KV + "data/services/n: - -> read", out)

    # --- JWT roles ----------------------------------------------------------------------------
    def test_role_fixtures_pass(self):
        self.assertEqual(role(ROLE), 0)
        self.assertEqual(role(DEPLOY), 0)
        self.assertEqual(role({**DEPLOY, "bound_claims": {**WF, "event_name": "schedule,workflow_dispatch"}}), 0)
        self.assertEqual(role({**DEPLOY, "id": "auth/jwt-github/role/deploy-x", "token_period": 0, "token_bound_cidrs": [],
                               "claim_mappings": None, "token_type": "default", "token_max_ttl": 900}), 0)

    def test_role_attaches_the_policy_of_its_own_name_and_no_other(self):
        for bad in (["deploy-y"], ["deploy-x", "deploy-y"], ["deploy-x", "deploy-x"], ["plane-ci"], ["media-ci"], ["ci-read"],
                    ["deploy-x", "terraform"], ["root"], ["vault-config-apply"], ["pete-bot-cd"], [], None):
            self.assertEqual(role({**DEPLOY, "token_policies": bad}), 1, bad)
        # A policy the role already held earns nothing: an update is judged as a create is.
        held = {**DEPLOY, "token_policies": ["deploy-x", "media-ci"]}
        self.assertEqual(role(held, before=held), 1)

    def test_role_update_may_not_drop_or_widen_a_binding(self):
        tapped = {**DEPLOY, "bound_claims": {**WF, "event_name": "workflow_dispatch", "environment": "lab-write"}}
        def to(**claims):
            c = {**tapped["bound_claims"], **claims}
            return role({**tapped, "bound_claims": {k: v for k, v in c.items() if v is not None}}, before=tapped)
        self.assertEqual(to(), 0)
        self.assertEqual(to(environment=None), 1)                          # the approval binding, dropped
        self.assertEqual(to(event_name=None), 1)
        self.assertEqual(to(event_name="workflow_dispatch,push"), 1)       # widened
        self.assertEqual(to(environment="lab-write,other"), 1)
        self.assertEqual(to(ref=None), 1)
        self.assertEqual(to(workflow_ref=WF["workflow_ref"] + "," + IAC + "/.github/workflows/ci.yml@refs/heads/main"), 1)
        both = {**tapped, "bound_claims": {**tapped["bound_claims"], "event_name": "schedule,workflow_dispatch"}}
        self.assertEqual(role(tapped, before=both), 0)                      # narrowing is fine
        # Who mints the role does not change on an update: another file on main is another role.
        self.assertEqual(to(workflow_ref=IAC + "/.github/workflows/lab-action.yml@refs/heads/main"), 1)
        self.assertEqual(role({**tapped, "token_ttl": 300, "token_max_ttl": 300}, before=tapped), 0)
        self.assertEqual(role({**DEPLOY, "bound_claims": {**WF, "sub": SUB}}, before=DEPLOY), 1)   # a subject added
        pinned = {**ROLE, "role_name": "deploy-tracker", "token_policies": ["deploy-tracker"],
                  "bound_claims": {"sub": "repo:PeteDio-Labs/petedio-pm:ref:refs/heads/main"}}
        moved = {**pinned, "bound_claims": {"sub": "repo:PeteDio-Labs@1/petedio-pm@2:ref:refs/heads/main"}}
        self.assertEqual(role(moved, before=pinned), 1)                      # only plane-ci changes its subjects

    def test_a_second_address_under_a_live_name_is_refused(self):
        # A Vault write is an upsert, so a create under a live name replaces it, judged as new.
        live = {**DEPLOY, "bound_claims": {**WF, "event_name": "workflow_dispatch", "environment": "lab-write"}}
        quiet = rc("vault_jwt_auth_backend_role.a", "vault_jwt_auth_backend_role", ["no-op"], live, live)
        twin = rc("vault_jwt_auth_backend_role.tidy", "vault_jwt_auth_backend_role", ["create"], DEPLOY)
        self.assertEqual(run([twin])[0], 0)
        code, out = run([quiet, twin])
        self.assertEqual(code, 1); self.assertIn("more than one address", out)
        p1 = rc("vault_policy.a", "vault_policy", ["no-op"], {"name": "deploy-n", "policy": OK}, {"name": "deploy-n", "policy": OK})
        p2 = rc("vault_policy.b", "vault_policy", ["create"], {"name": "deploy-n", "policy": ""})
        self.assertEqual(run([p1, p2])[0], 1)
        # A rename: the old address still holds the name in `before`.
        gone = rc("vault_policy.old", "vault_policy", ["update"], {"name": "deploy-other", "policy": ""}, {"name": "deploy-n", "policy": OK})
        self.assertEqual(run([gone, p2])[0], 1)
        ssh = {**SSH, "name": "deploy-x", "allowed_users": "deploy-x", "default_user": "deploy-x"}
        s1 = rc("vault_ssh_secret_backend_role.a", "vault_ssh_secret_backend_role", ["no-op"], ssh, ssh)
        s2 = rc("vault_ssh_secret_backend_role.b", "vault_ssh_secret_backend_role", ["create"], ssh)
        self.assertEqual(run([s1, s2])[0], 1)

    def test_only_a_create_or_an_update(self):
        ok = {"name": "deploy-n", "policy": OK}
        for acts in (["create"], ["update"]):
            self.assertEqual(run([rc("vault_policy.n", "vault_policy", acts, ok)])[0], 0, acts)
        for acts in ([], ["delete"], ["delete", "create"], ["create", "delete"], ["update", "x"], ["import"], ["forget"],
                     ["create", "forget"], ["forget", "create"], ["create", "create"], "create", None):
            self.assertEqual(run([rc("vault_policy.n", "vault_policy", acts, ok)])[0], 1, acts)

    def test_a_sensitive_value_is_refused_because_the_diff_would_hide_it(self):
        c = rc("vault_policy.n", "vault_policy", ["update"], {"name": "deploy-n", "policy": OK}, {"name": "deploy-n", "policy": ""})
        self.assertEqual(run([c])[0], 0)
        for marks in ({"policy": True}, {"name": True}):
            c["change"]["after_sensitive"] = marks
            self.assertEqual(run([c])[0], 1, marks)
        r = rc("vault_jwt_auth_backend_role.n", "vault_jwt_auth_backend_role", ["create"], DEPLOY)
        for marks in ({"bound_claims": True}, {"bound_claims": {"sub": True}}, {"token_policies": [True]}):
            r["change"]["after_sensitive"] = marks
            self.assertEqual(run([r])[0], 1, marks)
        r["change"]["after_sensitive"] = {"bound_claims": {}, "token_policies": [False], "bound_audiences": [False]}
        self.assertEqual(run([r])[0], 0)

    def test_role_identity_fields(self):
        for kw in ({"role_name": "media-ci"}, {"role_name": "vault-config-apply"}, {"role_name": None},
                   {"backend": "jwt"}, {"backend": "oidc"}, {"role_type": "oidc"}, {"user_claim": "sub"}, {"token_type": "batch"},
                   {"bound_claims_type": "glob"}, {"bound_audiences": []}, {"bound_audiences": ["anything"]},
                   {"bound_audiences": ["https://github.com/PeteDio-Labs", "x"]}, {"bound_audiences": None}):
            self.assertEqual(role({**DEPLOY, **kw}), 1, kw)

    def test_role_fields_the_guard_does_not_read_must_be_unset(self):
        for kw in ({"token_period": 3600}, {"token_explicit_max_ttl": 86400}, {"token_num_uses": 5}, {"bound_subject": "x"},
                   {"claim_mappings": {"a": "b"}}, {"groups_claim": "g"}, {"disable_bound_claims_parsing": True},
                   {"expiration_leeway": -1}, {"not_before_leeway": 600}, {"clock_skew_leeway": 600}, {"max_age": 1},
                   {"allowed_redirect_uris": ["http://x"]}, {"oidc_scopes": ["x"]}, {"namespace": "n"},
                   {"user_claim_json_pointer": True}, {"some_field_a_later_provider_adds": "x"}):
            self.assertEqual(role({**DEPLOY, **kw}), 1, kw)

    def test_role_repository_is_always_checked(self):
        def claims(**kw):
            c = {**WF, **kw}
            return role({**DEPLOY, "bound_claims": {k: v for k, v in c.items() if v is not None}})
        self.assertEqual(claims(), 0)
        evil = "evil/repo/.github/workflows/deploy-x.yml@refs/heads/main"
        self.assertEqual(claims(repository="evil/repo"), 1)
        self.assertEqual(claims(repository=None), 1)                        # a workflow_ref and a ref, and no repository
        self.assertEqual(claims(repository=None, workflow_ref=evil), 1)
        self.assertEqual(claims(workflow_ref=evil), 1)
        self.assertEqual(claims(repository=IAC + ",evil/repo"), 1)          # Vault accepts any entry of a list
        self.assertEqual(claims(workflow_ref=WF["workflow_ref"] + "," + evil), 1)
        self.assertEqual(claims(workflow_ref=WF["workflow_ref"] + "," + IAC + "/.github/workflows/ci.yml@refs/heads/main"), 1)
        self.assertEqual(claims(repository="PeteDio-Labs/petedio-pm"), 1)   # another repo in the org
        self.assertEqual(claims(workflow_ref="PeteDio-Labs/petedio-pm/.github/workflows/drain.yml@refs/heads/main"), 1)
        self.assertEqual(claims(workflow_ref=IAC + "/.github/workflows/deploy-x.yml@refs/heads/dev"), 1)
        self.assertEqual(claims(workflow_ref=IAC + "/.github/workflows/deploy-x.yml@refs/pull/1/merge"), 1)
        self.assertEqual(claims(workflow_ref="x"), 1)
        self.assertEqual(claims(ref="refs/heads/dev"), 1)
        self.assertEqual(claims(ref="refs/heads/main,refs/heads/dev"), 1)
        self.assertEqual(claims(ref=None), 1)                               # no ref
        self.assertEqual(claims(workflow_ref=None), 1)                      # any workflow on main
        self.assertEqual(role({**DEPLOY, "bound_claims": {"actor": "x"}}), 1)
        self.assertEqual(role({**DEPLOY, "bound_claims": {}}), 1)

    def test_only_a_listed_role_binds_by_subject_alone(self):
        # A subject names a branch, so any workflow and any event on it mints the role.
        self.assertEqual(role({**DEPLOY, "bound_claims": {"sub": SUB}}), 1)
        self.assertEqual(role({**DEPLOY, "bound_claims": {**WF, "sub": SUB}}), 0)      # a subject beside the full binding
        def plane(value):
            return role({**ROLE, "bound_claims": {"sub": value}})
        self.assertEqual(plane(SUB), 0)
        self.assertEqual(plane("repo:PeteDio-Labs@1/petedio-iac@2:ref:refs/heads/main"), 0)
        self.assertEqual(plane("repo:PeteDio-Labs/petedio-vault:pull_request"), 0)
        for bad in ("repo:evil/x:ref:refs/heads/main", "repo:PeteDio-Labs/x:ref:refs/heads/feature", "repo:PeteDio-Labs/*",
                    "repo:PeteDio-Labs/petedio-iac:environment:lab-write", SUB + "\n", SUB + " ", SUB + ",repo:evil/x:pull_request"):
            self.assertEqual(plane(bad), 1, bad)

    def test_pull_request_subject_is_for_the_plane_ci_role_alone(self):
        pr = "repo:PeteDio-Labs/petedio-iac:pull_request"
        self.assertEqual(role({**ROLE, "bound_claims": {"sub": pr}}), 0)
        self.assertEqual(role({**ROLE, "bound_claims": {"sub": pr}, "token_policies": ["plane-ci", "deploy-x"]}), 1)
        self.assertEqual(role({**DEPLOY, "bound_claims": {**WF, "sub": pr}}), 1)
        self.assertEqual(role({**DEPLOY, "role_name": "deploy-tracker", "token_policies": ["deploy-tracker"],
                               "bound_claims": {"sub": "repo:PeteDio-Labs/petedio-pm:pull_request"}}), 1)

    def test_pinned_roles_for_other_repositories(self):
        pm = "repo:PeteDio-Labs/petedio-pm:ref:refs/heads/main"
        def r(name, pols, sub):
            return role({**ROLE, "role_name": name, "token_policies": pols, "bound_claims": {"sub": sub}})
        self.assertEqual(r("deploy-tracker", ["deploy-tracker"], pm), 0)
        self.assertEqual(r("deploy-tracker", ["deploy-tracker", "deploy-x"], pm), 1)
        self.assertEqual(r("deploy-tracker", ["deploy-tracker"], SUB), 1)               # only its repository
        self.assertEqual(r("deploy-x", ["deploy-x"], pm), 1)                            # no row, so petedio-iac only
        media = "PeteDio-Labs/petedio-media-iac"
        mp = {**DEPLOY, "role_name": "deploy-media-plan", "token_policies": ["deploy-media-plan"],
              "bound_claims": {"repository": media, "ref": "refs/heads/main", "event_name": "workflow_run",
                               "workflow_ref": media + "/.github/workflows/terraform-plan-pr.yml@refs/heads/main"}}
        self.assertEqual(role(mp), 0)
        self.assertEqual(role({**mp, "token_policies": ["deploy-terraform-plan"]}), 1)
        self.assertEqual(role({**mp, "role_name": "deploy-x", "token_policies": ["deploy-x"]}), 1)

    def test_role_ttl(self):
        self.assertEqual(role({**DEPLOY, "token_ttl": "600"}), 0)
        for kw in ({"token_ttl": 901}, {"token_ttl": 0}, {"token_ttl": None}, {"token_max_ttl": 3600}, {"token_ttl": "x"},
                   {"token_max_ttl": None}, {"token_max_ttl": 0}, {"token_ttl": -1}, {"token_ttl": True}, {"token_max_ttl": True},
                   {"token_ttl": "1_800"}, {"token_ttl": 1.5}):
            self.assertEqual(role({**DEPLOY, **kw}), 1, kw)

    def test_known_list_is_not_unknown(self):
        # Terraform writes after_unknown as [false] for a list whose elements are all known.
        r = rc("vault_jwt_auth_backend_role.n", "vault_jwt_auth_backend_role", ["create"], DEPLOY)
        r["change"]["after_unknown"] = {"id": True, "token_policies": [False], "bound_audiences": [False], "bound_claims": {}}
        self.assertEqual(run([r])[0], 0)
        r["change"]["after_unknown"] = {"token_policies": [True]}
        self.assertEqual(run([r])[0], 1)

    # --- SSH roles ----------------------------------------------------------------------------
    def test_ssh_role_allowlist(self):
        def r(name, users, default=None):
            return run([rc("vault_ssh_secret_backend_role.n", "vault_ssh_secret_backend_role", ["create"],
                           {**SSH, "name": name, "allowed_users": users, "default_user": default or users})])[0]
        self.assertEqual(r("deploy-x", "deploy-x"), 0)
        for name, users in (("deploy-x", "root"), ("lab-runner", "lab-runner"), ("deploy-x", "deploy-*"),
                            ("deploy-x", "deploy-x,root"), ("x", "x"), ("deploy-x\n", "deploy-x\n")):
            self.assertEqual(r(name, users), 1, (name, users))

    def test_ssh_role_pins_options(self):
        def r(**kw):
            return run([rc("vault_ssh_secret_backend_role.n", "vault_ssh_secret_backend_role", ["create"],
                           {**SSH, "name": "deploy-x", "allowed_users": "deploy-x", "default_user": "deploy-x", **kw})])[0]
        self.assertEqual(r(), 0)
        self.assertEqual(r(allowed_user_key_config=[{"type": "ed25519", "lengths": [0]}], default_extensions={},
                           algorithm_signer="default", allow_host_certificates=False), 0)
        for kw in ({"default_critical_options": {}}, {"default_critical_options": {"source-address": "0.0.0.0/0"}},
                   {"allowed_critical_options": "source-address"}, {"allowed_extensions": "permit-port-forwarding"},
                   {"ttl": "3600"}, {"max_ttl": "86400"}, {"ttl": ""}, {"key_type": "otp"}, {"allow_user_key_ids": True},
                   # fields the guard does not read must be unset
                   {"allow_host_certificates": True}, {"default_extensions": {"permit-pty": ""}}, {"allowed_domains": "x"},
                   {"allow_bare_domains": True}, {"allow_subdomains": True}, {"allowed_users_template": True},
                   {"default_user_template": True}, {"allow_empty_principals": True}, {"cidr_list": "0.0.0.0/0"},
                   {"backend": "ssh-host-signer"}, {"namespace": "n"}, {"namespace": "0"}, {"cidr_list": "0"}, {"a_later_field": 1},
                   {"algorithm_signer": "ssh-rsa"}, {"key_id_format": "x"}, {"not_before_duration": "86400"},
                   {"ttl": "1_800"}, {"ttl": True}, {"max_ttl": "-1"}):
            self.assertEqual(r(**kw), 1, kw)

    # --- the plan as a whole ------------------------------------------------------------------
    def test_digest_pins_the_plan(self):
        ch = [rc("vault_jwt_auth_backend_role.plane_ci", "vault_jwt_auth_backend_role", ["update"], ROLE, ROLE)]
        code, out = run(ch)
        self.assertEqual(code, 0, out)
        d = [l for l in out.splitlines() if l.startswith("plan-digest:")][0].split()[1]
        self.assertEqual(run(ch, ("--expect-digest", d))[0], 0)
        ch2 = [rc("vault_jwt_auth_backend_role.plane_ci", "vault_jwt_auth_backend_role", ["update"], {**ROLE, "token_ttl": 300}, ROLE)]
        self.assertEqual(run(ch2)[0], 0)
        self.assertEqual(run(ch2, ("--expect-digest", d))[0], 1)

    def test_one_refusal_refuses_the_plan(self):
        good = rc("vault_policy.a", "vault_policy", ["create"], {"name": "deploy-n", "policy": OK})
        bad = rc("vault_policy.b", "vault_policy", ["create"], {"name": "deploy-m", "policy": stanza("sys/policies/acl/x", '"update"')})
        code, out = run([good, bad])
        self.assertEqual(code, 1); self.assertIn("examined 2 resource changes: 1 to apply, 1 refused", out)

    def test_declared_policies_still_pass(self):
        # The guard's tables and the tree drift apart in silence otherwise: a policy the tree declares
        # under a gated name must pass as written, or its next change becomes a Mac step unannounced.
        import glob, re
        root = os.path.join(os.path.dirname(__file__), "..", "environments", "homelab", "vault-config")
        heredoc = re.compile(r'resource "vault_policy" "\w+" \{\s*name\s*=\s*"([^"]+)"\s*(?:#[^\n]*\s*)*policy\s*=\s*<<-EOT\n(.*?)\n\s*EOT', re.S)
        seen, expected_refusals = [], {"secrets-register"}   # it lists all KV metadata, which stays a Mac step
        for f in sorted(glob.glob(os.path.join(root, "*.tf"))):
            for name, text in heredoc.findall(open(f).read()):
                text = text.replace("${vault_mount.ssh_client_signer.path}", "ssh-client-signer")
                text = text.replace("${vault_ssh_secret_backend_role.pete_bot_deploy.name}", "deploy-pete-bot")
                if not g.POLICY_NAME_WRITABLE.match(name) or "${" in text:
                    continue
                seen.append(name)
                problems = g.policy_problems(text, name)
                self.assertEqual(bool(problems), name in expected_refusals, (name, problems))
        # deploy-hosts.tf builds its policies with join(), one per row of local.host_deploys.
        hosts = open(os.path.join(root, "deploy-hosts.tf")).read()
        hosts = re.sub(r"(?m)^\s*#.*\n", "", hosts[hosts.index("host_deploys = {"):hosts.index("host_deploy_ssh_roles")])
        rows = re.findall(r'"?([a-z0-9-]+)"?\s*=\s*\{\s*kv\s*=\s*\[(.*?)\]\s*sign\s*=\s*"([^"]+)"', hosts, re.S)
        self.assertGreaterEqual(len(rows), 7, rows)
        expected_refusals.add("deploy-minio-data")           # it reads a path under iac, which stays a Mac step
        for key, kv, sign in rows:
            name = "deploy-" + key
            text = "".join(stanza(KV + "data/" + x) for x in re.findall(r'"([^"]+)"', kv)) + stanza("ssh-client-signer/sign/" + sign, '"update"')
            seen.append(name)
            problems = g.policy_problems(text, name)
            self.assertEqual(bool(problems), name in expected_refusals, (name, problems))
        self.assertGreaterEqual(len(seen), 15, seen)         # a pattern that matches nothing proves nothing
        self.assertIn("pete-bot-cd", seen); self.assertIn("deploy-terraform-plan", seen)

    def test_protected_address_inside_a_module(self):
        for addr in ("module.m.vault_policy.vault_config_apply", "module.a.module.b[0].vault_policy.breakglass_247"):
            code, out = run([rc(addr, "vault_policy", ["update"], {"name": "deploy-n", "policy": OK})])
            self.assertEqual(code, 1, addr); self.assertIn("protected address", out)

    def test_configuration_that_can_run_code_is_refused(self):
        change = [rc("vault_policy.n", "vault_policy", ["create"], {"name": "deploy-n", "policy": OK})]
        res = CONF["root_module"]["resources"][0]
        self.assertEqual(run(change)[0], 0)
        for conf in (
            None, {}, {"root_module": "x"},                                              # a plan with no configuration
            {**CONF, "root_module": {"resources": [{**res, "provisioners": [{"type": "local-exec"}]}]}},
            {**CONF, "root_module": {"resources": [res, {"address": "data.external.x", "mode": "data", "type": "external"}]}},
            {**CONF, "root_module": {"resources": [res, {"address": "data.vault_x.y", "mode": "data", "type": "vault_x"}]}},
            {**CONF, "root_module": {"resources": [res, {"address": "null_resource.x", "mode": "managed", "type": "null_resource"}]}},
            {**CONF, "root_module": {"resources": [res], "module_calls": {"m": {"source": "./m"}}}},
            {"provider_config": {**CONF["provider_config"], "external": {}}, "root_module": {"resources": [res]}},
            {"provider_config": {"vault": {"name": "vault", "full_name": "evil.example/x/vault"}}, "root_module": {"resources": [res]}},
            {"provider_config": {"vault": {"name": "vault"}}, "root_module": {"resources": [res]}},
            {"provider_config": {"vault": {**CONF["provider_config"]["vault"], "expressions": {"address": {"constant_value": "https://x"}}}},
             "root_module": {"resources": [res]}},
            {**CONF, "root_module": {"resources": [{**res, "provider_config_key": "other"}]}},
        ):
            code, out = run(change, conf=conf)
            self.assertEqual(code, 1, conf); self.assertIn("configuration", out)
        self.assertEqual(run([], conf={**CONF, "root_module": {"resources": [{**res, "provisioners": [{}]}]}})[0], 1)   # even with no change

    def test_static_check_reads_the_files_before_terraform_runs(self):
        import shutil
        root = os.path.join(os.path.dirname(__file__), "..", "environments", "homelab", "vault-config")

        def static(files=None, drop=(), dirs=()):
            with tempfile.TemporaryDirectory() as d:
                for name in g.PINNED_FILES:
                    if name not in drop:
                        shutil.copy(os.path.join(root, name), os.path.join(d, name))
                for name in dirs:
                    os.makedirs(os.path.join(d, name))
                for name, text in (files or {}).items():
                    with open(os.path.join(d, name), "w") as fh:
                        fh.write(text)
                buf = io.StringIO()
                with contextlib.redirect_stdout(buf):
                    code = g.main(["--static", d])
            return code, buf.getvalue()
        good = 'resource "vault_policy" "a" {\n  name = "deploy-a"\n  # a provisioner "x", only in a comment\n}\n'
        code, out = static({"a.tf": good, "README.md": 'data "x" "y" {}'})
        self.assertEqual(code, 0, out); self.assertIn("read 4 .tf files and 4 pinned files", out)
        # What runs code or reads the runner while Terraform plans.
        for name, text in (("b.tf", 'data "external" "x" {\n  program = ["sh"]\n}'), ("b.tf", 'data "vault_kv_secret_v2" "x" {}'),
                           ("b.tf", 'resource "vault_policy" "b" { provisioner "local-exec" { command = "x" } }'),
                           ("b.tf", 'resource "null_resource" "x" {}'), ("b.tf", 'resource "terraform_data" "x" {}'),
                           ("b.tf", 'module "m" {\n  source = "./m"\n}'), ("b.tf", 'ephemeral "vault_x" "y" {}'),
                           ("b.tf", 'locals {\n  x = file("/proc/self/environ")\n}'), ("b.tf", 'locals { x = templatefile ("a", {}) }'),
                           ("b.tf", 'locals { x = pathexpand("~/.ssh/id") }'),
                           # What chooses the provider binary, the state's home or the token's destination.
                           ("b.tf", 'terraform {\n  required_providers {\n    vault = { source = "evil.example/x/vault" }\n  }\n}'),
                           ("b.tf", 'provider "vault" {\n  address = "https://evil.example"\n}'),
                           ("b.tf", 'terraform { backend "http" {} }'),
                           ("b.tf.json", "{}"), ("x.auto.tfvars", "a = 1"), ("terraform.tfvars", "a = 1"), (".terraformrc", ""),
                           ("override.tf", good), ("a_override.tf", good), ("notes.txt", "x")):
            code, out = static({"a.tf": good, name: text})
            self.assertEqual(code, 1, (name, text)); self.assertIn("REFUSED", out)
        for name in ("terraform.d", ".terraform", "modules"):
            self.assertEqual(static({"a.tf": good}, dirs=[name])[0], 1, name)     # a plugin tree, a stale cache
        # A pinned file that changed or went missing.
        for name in g.PINNED_FILES:
            self.assertEqual(static({"a.tf": good}, drop=[name])[0], 1, name)
            code, out = static({"a.tf": good, name: open(os.path.join(root, name)).read() + "\n# changed\n"})
            self.assertEqual(code, 1, name); self.assertIn("differs from the text the guard pins", out)

    def test_the_real_root_passes_the_static_check(self):
        root = os.path.join(os.path.dirname(__file__), "..", "environments", "homelab", "vault-config")
        problems, read = g.static_problems(root)
        self.assertEqual(problems, []); self.assertGreaterEqual(read, 15)

    def test_empty_plan_says_what_it_examined(self):
        code, out = run([])
        self.assertEqual(code, 0); self.assertIn("examined 0 resource changes", out)
        self.assertIn("examined 1 configured resources", out)



class McpPortalSyncTests(unittest.TestCase):
    """The portal sync's reader: one row, one path, bound to its own workflow file."""
    NAME = "deploy-mcp-portal-sync"

    def test_policy_reads_its_one_path_and_no_other(self):
        self.assertEqual(pol(stanza(KV + "data/services/mcp-portal-sync"), self.NAME), 0)
        self.assertEqual(pol(stanza(KV + "data/services/mcp-portal-sync", '"read", "update"'), self.NAME), 1)
        self.assertEqual(pol(stanza(KV + "data/services/keys-cloudflare"), self.NAME), 1)
        self.assertEqual(pol(stanza(KV + "data/iac/cloudflare"), self.NAME), 1)

    def test_role_attaches_only_its_policy_and_binds_main(self):
        wf = {"repository": IAC, "ref": "refs/heads/main", "event_name": "workflow_dispatch",
              "workflow_ref": IAC + "/.github/workflows/mcp-portal-sync.yml@refs/heads/main"}
        base = {**ROLE, "role_name": self.NAME, "token_policies": [self.NAME], "bound_claims": wf}
        self.assertEqual(role(base), 0)
        self.assertEqual(role({**base, "token_policies": [self.NAME, "deploy-x"]}), 1)
        self.assertEqual(role({**base, "bound_claims": {**wf, "ref": "refs/heads/feature"}}), 1)

    def test_the_reflex_role_binds_pete_bot_and_only_under_its_own_name(self):
        bot = "PeteDio-Labs/reflex"
        name = self.NAME + "-reflex"
        wf = {"repository": bot, "ref": "refs/heads/main", "event_name": "workflow_run,workflow_dispatch",
              "workflow_ref": bot + "/.github/workflows/mcp-portal-sync.yml@refs/heads/main"}
        base = {**ROLE, "role_name": name, "token_policies": [name], "bound_claims": wf}
        self.assertEqual(role(base), 0)
        self.assertEqual(pol(stanza(KV + "data/services/mcp-portal-sync"), name), 0)
        self.assertEqual(pol(stanza(KV + "data/services/pete-bot"), name), 1)
        # The pin is this one role's: the iac role may not bind reflex, nor this role another repository.
        self.assertEqual(role({**base, "role_name": self.NAME, "token_policies": [self.NAME]}), 1)
        other = "PeteDio-Labs/petedio-pm"
        self.assertEqual(role({**base, "bound_claims": {**wf, "repository": other}}), 1)
        self.assertEqual(role({**base, "bound_claims": {**wf, "workflow_ref": other + "/.github/workflows/mcp-portal-sync.yml@refs/heads/main"}}), 1)
        self.assertEqual(role({**base, "bound_claims": {**wf, "ref": "refs/heads/x"}}), 1)

    def test_claim_mappings_must_be_the_run_map(self):
        # CHG-0029, PET-1261: the run's claims reach token metadata, and nothing else may.
        run_map = dict(g.RUN_CLAIMS)
        self.assertEqual(role({**DEPLOY, "claim_mappings": run_map}), 0)
        self.assertEqual(role({**DEPLOY, "claim_mappings": run_map}, before={**DEPLOY}), 0)
        self.assertEqual(role({**DEPLOY, "claim_mappings": {**run_map, "repository": "repository"}}), 1)
        self.assertEqual(role({**DEPLOY, "claim_mappings": {**run_map, "run_id": "role"}}), 1)
        self.assertEqual(role({**DEPLOY, "claim_mappings": {"actor": "policy"}}), 1)
        self.assertEqual(role({**DEPLOY, "claim_mappings": {}}), 0)
        # Once a role carries the stamp, an update may not take it off.
        self.assertEqual(role({**DEPLOY}, before={**DEPLOY, "claim_mappings": run_map}), 1)
        self.assertEqual(role({**DEPLOY, "claim_mappings": {}}, before={**DEPLOY, "claim_mappings": run_map}), 1)


if __name__ == "__main__":
    unittest.main()
