# vault-config-plan and vault-config-apply: the gated path that applies this root from CI.
#
# vault-config stays out of the normal apply-on-merge job on purpose: it holds every policy and
# auth role in the lab. These two roles let .github/workflows/vault-config-apply.yml plan it
# freely and apply it after Pedro approves the `lab-write` environment. Layers, outermost first:
#
#  1. Binding. Each role is bound to the repository, main, workflow_dispatch and that one workflow
#     file. The apply role is also bound to environment lab-write, so Vault refuses it until Pedro
#     approves the job. Both tokens last 10 minutes.
#  2. Guard. scripts/vault-config-guard.py runs in both jobs and refuses deletes, protected
#     addresses and anything that widens access (policies on sys/, auth/ or identity/, privileged
#     policies on a role, ssh roles for root). The apply job re-plans and applies only if the plan
#     digest matches the one the plan job printed.
#  3. This policy. Writes are an explicit allowlist, so everything else is default deny: the
#     apply token can create and update only `deploy-*` policies and JWT and SSH roles, plus the
#     `plane-ci` and `secrets-register` roles and policies, and updates to the `pete-bot-cd` policy. It has no delete, and no write on its
#     own policy or role, break-glass, userpass, MFA, the audit device or the SSH CA. It keeps read
#     on all of them, because a full refresh of this root reads every resource it manages.
#
# ⚠ THE FIRST APPLY OF THIS FILE IS A MAC STEP. The guard protects these resources, so the gated
# path can never change them; edit them only through scripts/apply-vault-config.sh.
# ⚠ UNTESTED PATH LIST. The paths below come from reading the resources in this root. Run the
# workflow's plan job first: a missing path shows as a 403 naming it, and the fix is one reviewed PR.
locals {
  vc_read_paths = <<-EOT
    path "kv/data/iac/minio" {
      capabilities = ["read"]
    }
    path "sys/policies/acl" {
      capabilities = ["list"]
    }
    path "sys/policies/acl/*" {
      capabilities = ["read", "list"]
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
    # Refreshing the audit device needs sudo on its read. No write is granted on sys/audit.
    path "sys/audit" {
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
    # The two rate-limit quotas in quotas.tf (PET-947). Without this read, every plan, apply and watch run
    # stops with "error checking if Resource Rate Limit Quota public-global exists ... Code: 403"
    # (run 48813851050). Read only: a quota changes through scripts/apply-vault-config.sh on the Mac.
    path "sys/quotas/rate-limit/*" {
      capabilities = ["read"]
    }
    # The portfolio's AWS engine role (portfolio-deploy.tf, PET-823). Read only, and no creds path.
    path "aws-portfolio/roles/*" {
      capabilities = ["read"]
    }
    # The two vault_auth_backend resources (userpass, oidc) read each mount's tune settings. Vault 2.2.2 answers
    # that read with 403 unless the token also holds sudo, and the plan stops with "error reading tune information
    # from Vault" (run 48817613673). The grant covers the tune read of one auth mount at a time, with no write.
    path "sys/mounts/auth/+/tune" {
      capabilities = ["read", "sudo"]
    }
  EOT
}

resource "vault_policy" "vault_config_plan" {
  name   = "vault-config-plan"
  policy = local.vc_read_paths
}

resource "vault_policy" "vault_config_apply" {
  name = "vault-config-apply"

  policy = <<-EOT
    ${local.vc_read_paths}

    # Create and update only, on named paths. No delete, so a bug in the guard still cannot remove
    # a live resource. Any path not listed here is default deny for writes.
    path "sys/policies/acl/deploy-*" {
      capabilities = ["create", "update", "read", "list"]
    }
    path "sys/policies/acl/plane-ci" {
      capabilities = ["update", "read"]
    }
    path "sys/policies/acl/secrets-register" {
      capabilities = ["update", "read"]
    }
    # pete-bot-cd: update only, and the guard pins its path set (CD_POLICIES). Its role stays a Mac step.
    path "sys/policies/acl/pete-bot-cd" {
      capabilities = ["update", "read"]
    }
    path "auth/jwt-github/role/deploy-*" {
      capabilities = ["create", "update", "read", "list"]
    }
    path "auth/jwt-github/role/plane-ci" {
      capabilities = ["update", "read"]
    }
    path "auth/jwt-github/role/secrets-register" {
      capabilities = ["update", "read"]
    }
    path "ssh-client-signer/roles/deploy-*" {
      capabilities = ["create", "update", "read", "list"]
    }
  EOT
}

resource "vault_jwt_auth_backend_role" "vault_config_plan" {
  backend           = vault_jwt_auth_backend.github.path
  role_name         = "vault-config-plan"
  role_type         = "jwt"
  user_claim        = "actor"
  bound_audiences   = [var.github_oidc_audience]
  bound_claims_type = "string"
  bound_claims = {
    repository   = var.github_repo
    ref          = "refs/heads/main"
    event_name   = "workflow_dispatch"
    workflow_ref = "${var.github_repo}/.github/workflows/vault-config-apply.yml@refs/heads/main"
  }
  token_policies = [vault_policy.vault_config_plan.name]
  token_ttl      = 600
  token_max_ttl  = 600
}

# The environment claim is what makes Pedro's approval a Vault requirement, not only a GitHub one.
resource "vault_jwt_auth_backend_role" "vault_config_apply" {
  backend           = vault_jwt_auth_backend.github.path
  role_name         = "vault-config-apply"
  role_type         = "jwt"
  user_claim        = "actor"
  bound_audiences   = [var.github_oidc_audience]
  bound_claims_type = "string"
  bound_claims = {
    repository   = var.github_repo
    ref          = "refs/heads/main"
    event_name   = "workflow_dispatch"
    environment  = "lab-write"
    workflow_ref = "${var.github_repo}/.github/workflows/vault-config-apply.yml@refs/heads/main"
  }
  token_policies = [vault_policy.vault_config_apply.name]
  token_ttl      = 600
  token_max_ttl  = 600
}

# vault-config-watch: the second control on the gated apply (PET-993). The guard reads a change
# before it lands. .github/workflows/vault-config-watch.yml reads Vault afterwards, on a schedule,
# and reports any policy or role that main does not declare or declares differently.
#
# The policy is the plan job's read paths plus one secret: the copy of pete-bot's notify token
# that the secrets-register job already uses, so a finding can DM Pedro. It writes nothing.
#
# ⚠ THE FIRST APPLY OF THESE TWO IS A MAC STEP, as for every vault_config_* address: the guard
# protects them, so the gated path cannot create the watch that watches it.
resource "vault_policy" "vault_config_watch" {
  name = "vault-config-watch"

  policy = <<-EOT
    ${local.vc_read_paths}

    path "kv/data/services/secrets-register" {
      capabilities = ["read"]
    }
  EOT
}

resource "vault_jwt_auth_backend_role" "vault_config_watch" {
  backend           = vault_jwt_auth_backend.github.path
  role_name         = "vault-config-watch"
  role_type         = "jwt"
  user_claim        = "actor"
  bound_audiences   = [var.github_oidc_audience]
  bound_claims_type = "string"
  bound_claims = {
    repository   = var.github_repo
    ref          = "refs/heads/main"
    event_name   = "schedule,workflow_dispatch"
    workflow_ref = "${var.github_repo}/.github/workflows/vault-config-watch.yml@refs/heads/main"
  }
  token_policies = [vault_policy.vault_config_watch.name]
  token_ttl      = 600
  token_max_ttl  = 600
}
