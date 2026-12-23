# vault-protected-plan and vault-protected-apply: the second tapped path for this root (PET-1028).
#
# vault-config-apply.yml applies deploy-* policies and roles and little else. Everything its guard
# refuses was a Mac run of scripts/apply-vault-config.sh with the root token. These two roles let
# .github/workflows/vault-config-protected-apply.yml apply most of that after Pedro approves the
# `vault-admin` environment. Layers, outermost first:
#
#  1. Binding. Each role is bound to the repository, main, workflow_dispatch and that one workflow
#     file. The apply role is also bound to environment vault-admin, which is a different tap from
#     lab-write, so approving a deploy never approves this. Both tokens last 10 minutes.
#  2. Guard. scripts/vault-config-guard.py --protected runs in both jobs. It refuses a delete or a
#     replace, every address and name that stays on the Mac, a role that carries a Mac-only
#     policy, and a policy that grants more than read on a path that decides who can do what in
#     Vault, unless the guard's PROTECTED_GRANTS table has a row for it.
#  3. This policy. It can create and update policies, JWT, AppRole and token roles, deploy-* SSH
#     roles and audit devices. It has no delete anywhere. It cannot write an auth mount, a
#     mount's config, userpass, MFA, the SSH CA, a quota or a secret mount, and it cannot make an
#     AppRole secret id or a token, or read a secret other than the state backend's key.
#     ⚠ The named read-only stanzas (its own policy and role, vault-config-*, break-glass) stop a
#     plan that slipped past the guard. They do not stop a person who holds the token: Vault
#     lowercases and trims a policy name after it checks the path, so `Vault-Config-Apply` and
#     ` vault-config-apply` are not matched by them and still land on vault-config-apply (proved
#     on Vault 2.0.1). No policy
#     can close that. The guard refuses every name that is not a plain lowercase name, and the audit watch
#     reports every write.
#  4. The audit watch (roles/vault-audit-watch) reports every privileged write this role makes,
#     from Vault's own audit log, so a write Pedro did not tap for does not pass in silence.
#
# ⚠ WHAT THE TAP MEANS. For 10 minutes the job on runner-write-250 holds a token that can write
# any policy and most roles. The guard reads the plan, not the runner: a runner that is already
# compromised can use the token directly, and with it make itself a policy and a role that read
# every secret. Treat a tap on vault-admin as lending root for 10 minutes to that one box. The controls for that are the runner's own gate
# (configure-runner-write.yml), the two-person shape of a reviewed PR plus a tap, and the watch.
#
# ⚠ THE FIRST APPLY OF THIS FILE IS A MAC STEP, and so is every later change to it: the guard
# treats vault_protected_* as Mac-only, and this policy cannot write itself.
locals {
  # Names this path may read and never write, at each place a policy or a role lives.
  vp_mac_only = ["vault-protected-*", "vault-config-*", "breakglass-*"]
  vp_named_places = [
    "sys/policies/acl",
    "auth/jwt-github/role",
    "auth/approle/role",
    "auth/token/roles",
  ]
  vp_read_only = join("\n", flatten([
    for place in local.vp_named_places : [
      for name in local.vp_mac_only : <<-EOT
        path "${place}/${name}" {
          capabilities = ["read"]
        }
      EOT
    ]
  ]))
}

resource "vault_policy" "vault_protected_plan" {
  name   = "vault-protected-plan"
  policy = local.vc_read_paths
}

resource "vault_policy" "vault_protected_apply" {
  name = "vault-protected-apply"

  policy = <<-EOT
    # Reads: the same set the gated apply's plan uses, written out here because a path may appear
    # once in a policy and several of these carry writes below.
    path "kv/data/iac/minio" {
      capabilities = ["read"]
    }
    path "sys/auth" {
      capabilities = ["read"]
    }
    path "sys/auth/*" {
      capabilities = ["read"]
    }
    path "sys/mounts" {
      capabilities = ["read"]
    }
    path "sys/mounts/*" {
      capabilities = ["read"]
    }
    path "sys/mounts/auth/+/tune" {
      capabilities = ["read", "sudo"]
    }
    path "auth/*" {
      capabilities = ["read", "list"]
    }
    path "ssh-client-signer/*" {
      capabilities = ["read", "list"]
    }
    path "identity/*" {
      capabilities = ["read", "list"]
    }
    path "aws-portfolio/roles/*" {
      capabilities = ["read"]
    }

    # Writes: create and update only. No delete anywhere, so a bug in the guard still cannot
    # remove a live resource.
    path "sys/policies/acl" {
      capabilities = ["list"]
    }
    path "sys/policies/acl/*" {
      capabilities = ["create", "update", "read", "list"]
    }
    path "auth/jwt-github/role/*" {
      capabilities = ["create", "update", "read", "list"]
    }
    path "auth/approle/role/*" {
      capabilities = ["create", "update", "read", "list"]
    }
    path "auth/token/roles/*" {
      capabilities = ["create", "update", "read", "list"]
    }
    # SSH roles: the first gate's names only. Any other SSH role stays a Mac step.
    path "ssh-client-signer/roles/deploy-*" {
      capabilities = ["create", "update", "read", "list"]
    }
    # Read, for the refresh. A quota changes from the Mac: one bad rate locks every caller out.
    path "sys/quotas/rate-limit/*" {
      capabilities = ["read"]
    }
    # Listing and enabling an audit device both need sudo. No delete: a device is added here and
    # removed only from the Mac.
    path "sys/audit" {
      capabilities = ["read", "sudo"]
    }
    path "sys/audit/*" {
      capabilities = ["create", "update", "read", "sudo"]
    }

    # A role is not a credential. These keep the role paths above from minting one.
    path "auth/approle/role/+/secret-id" {
      capabilities = ["deny"]
    }
    path "auth/approle/role/+/custom-secret-id" {
      capabilities = ["deny"]
    }

    # Mac-only names: read, so a refresh works, and nothing else.
    ${local.vp_read_only}
  EOT
}

resource "vault_jwt_auth_backend_role" "vault_protected_plan" {
  backend           = vault_jwt_auth_backend.github.path
  role_name         = "vault-protected-plan"
  role_type         = "jwt"
  user_claim        = "actor"
  bound_audiences   = [var.github_oidc_audience]
  bound_claims_type = "string"
  bound_claims = {
    repository   = var.github_repo
    ref          = "refs/heads/main"
    event_name   = "workflow_dispatch"
    workflow_ref = "${var.github_repo}/.github/workflows/vault-config-protected-apply.yml@refs/heads/main"
  }
  token_policies = [vault_policy.vault_protected_plan.name]
  token_ttl      = 600
  token_max_ttl  = 600
}

# The environment claim makes Pedro's approval of `vault-admin` a Vault requirement.
resource "vault_jwt_auth_backend_role" "vault_protected_apply" {
  backend           = vault_jwt_auth_backend.github.path
  role_name         = "vault-protected-apply"
  role_type         = "jwt"
  user_claim        = "actor"
  bound_audiences   = [var.github_oidc_audience]
  bound_claims_type = "string"
  bound_claims = {
    repository   = var.github_repo
    ref          = "refs/heads/main"
    event_name   = "workflow_dispatch"
    environment  = "vault-admin"
    workflow_ref = "${var.github_repo}/.github/workflows/vault-config-protected-apply.yml@refs/heads/main"
  }
  token_policies = [vault_policy.vault_protected_apply.name]
  token_ttl      = 600
  token_max_ttl  = 600
}
