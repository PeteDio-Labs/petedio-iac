#!/usr/bin/env python3
"""Tests for scripts/vault-config-watch.py (PET-993). Run: python3 scripts/test-vault-config-watch.py"""
import contextlib
import copy
import importlib.util
import io
import json
import os
import tempfile
import unittest

spec = importlib.util.spec_from_file_location("w", os.path.join(os.path.dirname(__file__), "vault-config-watch.py"))
w = importlib.util.module_from_spec(spec)
spec.loader.exec_module(w)


def res(rtype, addr, **values):
    return {"address": addr, "mode": "managed", "type": rtype, "values": values}


def change(addr, actions=("no-op",)):
    return {"address": addr, "change": {"actions": list(actions)}}


PLAN = {
    "planned_values": {"root_module": {
        "resources": [
            res("vault_policy", "vault_policy.a", name="deploy-a"),
            res("vault_policy", "vault_policy.ci", name="ci-read"),
            res("vault_jwt_auth_backend_role", "vault_jwt_auth_backend_role.a", role_name="deploy-a", backend="jwt-github"),
            res("vault_jwt_auth_backend_role", "vault_jwt_auth_backend_role.sso", role_name="admin", backend="oidc"),
            res("vault_mount", "vault_mount.kv", path="kv"),
        ],
        "child_modules": [{"resources": [
            res("vault_ssh_secret_backend_role", "module.m.vault_ssh_secret_backend_role.a", name="deploy-a", backend="ssh-client-signer"),
        ]}],
    }},
    "resource_changes": [change("vault_policy.a"), change("vault_policy.ci"), change("vault_jwt_auth_backend_role.a"),
                         change("data.vault_x.y", ("read",))],
}
LIVE = {"policies": ["default", "root", "deploy-a", "ci-read"], "jwt_roles": ["deploy-a"], "ssh_roles": ["deploy-a"]}


def run(plan=PLAN, live=LIVE):
    with tempfile.TemporaryDirectory() as d:
        pp, lp = os.path.join(d, "plan.json"), os.path.join(d, "live.json")
        for path, obj in ((pp, plan), (lp, live)):
            with open(path, "w") as fh:
                fh.write(obj if isinstance(obj, str) else json.dumps(obj))
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            code = w.main(["check", pp, lp])
    return code, buf.getvalue()


class T(unittest.TestCase):
    def test_matching_vault_is_ok_and_says_what_it_examined(self):
        code, out = run()
        self.assertEqual(code, 0, out)
        self.assertIn("vault-config-watch: ok. examined 4 planned resources and 3 of 3 live listings (4 managed names)", out)
        self.assertIn("policies: 2 in Vault, 2 managed, 0 unmanaged, 0 missing", out)

    def test_a_name_never_prints_as_more_than_one_token(self):
        for odd in ("a\nssh_roles: 9 in Vault", "a\rb", "a b", "a\u2028b", "a\x85b", '"a"', ""):
            live = dict(LIVE, policies=list(LIVE["policies"]) + [odd])
            code, out = run(live=live)
            self.assertEqual(code, 1, out)
            self.assertEqual(out.splitlines(), out.split("\n")[:-1], repr(odd))      # no stray separator
            self.assertEqual(sum(ln.startswith("ssh_roles:") for ln in out.split("\n")), 1)
            self.assertIn(f"  UNMANAGED  {json.dumps(odd)}  is in Vault", out)
        code, out = run(live=dict(LIVE, policies=list(LIVE["policies"]) + ["deploy-x/y.z"]))
        self.assertIn("  UNMANAGED  deploy-x/y.z  is in Vault", out)

    def test_vault_built_ins_are_not_findings_and_near_names_are(self):
        live = dict(LIVE, policies=list(LIVE["policies"]) + ["default", "root", "default-ceiling"])
        code, out = run(live=live)
        self.assertEqual(code, 0, out)
        for near in ("default-ceiling2", "default_ceiling", "Default-ceiling", "default-ceiling "):
            code, out = run(live=dict(LIVE, policies=list(LIVE["policies"]) + [near]))
            self.assertEqual(code, 1, near)
            self.assertIn("UNMANAGED", out)

    def test_unmanaged_name_is_a_finding_even_when_it_fits_a_declared_pattern(self):
        for kind in ("policies", "jwt_roles", "ssh_roles"):
            live = copy.deepcopy(LIVE)
            live[kind].append("deploy-b")           # the shape of every gated name, and still not declared
            code, out = run(live=live)
            self.assertEqual(code, 1, kind)
            self.assertIn("UNMANAGED  deploy-b", out)
            self.assertIn("FINDINGS", out)

    def test_one_name_at_two_addresses_is_a_finding(self):
        plan = copy.deepcopy(PLAN)
        plan["planned_values"]["root_module"]["resources"].append(res("vault_policy", "vault_policy.twin", name="deploy-a"))
        code, out = run(plan=plan)
        self.assertEqual(code, 1)
        self.assertIn("DUPLICATE  policies deploy-a (vault_policy.twin)", out)

    def test_missing_name_is_a_finding(self):
        live = copy.deepcopy(LIVE)
        live["jwt_roles"] = []
        code, out = run(live=live)
        self.assertEqual(code, 1)
        self.assertIn("MISSING    deploy-a", out)

    def test_a_role_on_another_mount_is_not_counted_as_jwt_github(self):
        live = copy.deepcopy(LIVE)
        live["jwt_roles"].append("admin")           # managed, but on the oidc mount, so not here
        self.assertEqual(run(live=live)[0], 1)

    def test_changed_or_drifted_resource_is_a_finding(self):
        plan = copy.deepcopy(PLAN)
        plan["resource_changes"][0] = change("vault_policy.a", ("update",))
        code, out = run(plan=plan)
        self.assertEqual(code, 1)
        self.assertIn("CHANGED    vault_policy.a ['update']", out)
        # Drift with a clean plan is a note: Terraform repeats it until an apply rewrites the state.
        plan = copy.deepcopy(PLAN)
        plan["resource_drift"] = [change("vault_policy.a", ("update",))]
        code, out = run(plan=plan)
        self.assertEqual(code, 0, out)
        self.assertNotIn("note: drift", out)                                                 # nothing differs
        self.assertIn("drift: 1 of 1 entries differ only in unset against empty", out)
        plan["resource_drift"][0]["change"].update(
            before={"alias_metadata": None, "oidc_scopes": None, "token_bound_cidrs": None, "x": ""},
            after={"alias_metadata": {}, "oidc_scopes": [], "token_bound_cidrs": [], "x": None})
        code, out = run(plan=plan)
        self.assertEqual(code, 0, out)
        self.assertNotIn("note: drift", out)
        for before, after in ((None, ["10.0.0.0/8"]), ([], ["a"]), ({}, {"k": "v"}), (None, False), (None, 0), (True, None), ("", "x")):
            plan["resource_drift"][0]["change"].update(before={"token_bound_cidrs": before}, after={"token_bound_cidrs": after})
            code, out = run(plan=plan)
            self.assertIn("note: drift vault_policy.a [token_bound_cidrs]", out, (before, after))
        plan["resource_drift"][0]["change"].update(before={"policy": "BODY-ONE", "name": "a", "id": "a"},
                                                   after={"policy": "BODY-TWO", "name": "a", "token_ttl": 5})
        code, out = run(plan=plan)
        self.assertIn("note: drift vault_policy.a [id,policy,token_ttl]  changed in Vault", out)
        self.assertNotIn("BODY", out)                                                       # names, never values

    def test_unread_listing_is_never_ok(self):
        for kind in ("policies", "jwt_roles", "ssh_roles"):
            for bad in (None, "x", {}, [1], [["deploy-a"]]):
                live = copy.deepcopy(LIVE)
                live[kind] = bad
                code, out = run(live=live)
                self.assertEqual(code, 3, (kind, bad))
                self.assertIn("NOT PROVED", out)
        live = copy.deepcopy(LIVE)
        del live["ssh_roles"]
        self.assertEqual(run(live=live)[0], 3)

    def test_empty_or_broken_input_is_never_ok(self):
        self.assertEqual(run(plan={})[0], 3)
        self.assertEqual(run(plan={"planned_values": {}, "resource_changes": []})[0], 3)     # examined nothing
        self.assertEqual(run(plan="not json")[0], 2)
        self.assertEqual(run(live="not json")[0], 2)
        self.assertEqual(run(live=[])[0], 3)
        self.assertEqual(run(plan=[])[0], 3)
        plan = copy.deepcopy(PLAN)
        plan["planned_values"]["root_module"]["resources"][0]["values"]["name"] = None       # unknown until apply
        code, out = run(plan=plan)
        self.assertEqual(code, 3)
        self.assertIn("UNKNOWN    vault_policy.a", out)

    def test_output_holds_no_policy_body_or_claim(self):
        plan = copy.deepcopy(PLAN)
        plan["planned_values"]["root_module"]["resources"][0]["values"]["policy"] = "BODY-MARKER"
        plan["resource_changes"][0] = {"address": "vault_policy.a", "change": {"actions": ["update"], "after": {"policy": "BODY-MARKER"}}}
        self.assertNotIn("BODY-MARKER", run(plan=plan)[1])

    def test_usage(self):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            self.assertEqual(w.main([]), 2)
            self.assertEqual(w.main(["check", "only-one"]), 2)


if __name__ == "__main__":
    unittest.main()
