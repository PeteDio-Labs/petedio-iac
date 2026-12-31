# rotate-secret — the two Vault roles .github/workflows/rotate-secret.yml signs in with (PET-1026).
#
# WHAT THEY CAN DO. Neither role can read a secret. `kv/subkeys/<path>` returns a record's field
# names and version with every value replaced by null. The apply role also writes the records
# secrets/rotations.yml lists: a whole record with create and update, or named fields with patch.
# Both writes carry check-and-set on the version the plan read, so a second writer is never lost.
# A seed (`action = seed`) adds a lab-made token for the first time. A seed of a new record gets
# `create` alone; a seed that adds a field gets `patch`, and the script refuses a present field.
#
# ONE PATH PER ENTRY. `scripts/rotate-secret.py check` reads this file on every pull request and
# fails when a policy grants a path more or a path less than rotations.yml needs. To add a token,
# add its entry there and its paths here in one pull request.
#
# HOW A CHANGE HERE APPLIES. A new path in a policy is a kv-only change, so it goes through the
# protected apply (docs/runbooks/vault-protected-apply.md). The two roles are created once from
# the Mac with scripts/apply-vault-config.sh: the protected gate refuses a new role whose policy
# writes secrets.
#
# WHO MINTS THEM. Only main, only workflow_dispatch and only rotate-secret.yml. The apply role
# also binds the lab-write environment, which only Pedro approves.

resource "vault_policy" "rotate_secret_plan" {
  name = "rotate-secret-plan"

  policy = <<-EOT
    path "kv/subkeys/services/backup-health" {
      capabilities = ["read"]
    }
    path "kv/subkeys/services/llm-gateway-coder" {
      capabilities = ["read"]
    }
    path "kv/subkeys/services/llm-gateway" {
      capabilities = ["read"]
    }
    path "kv/subkeys/services/hippocampus" {
      capabilities = ["read"]
    }
  EOT
}

resource "vault_policy" "rotate_secret" {
  name = "rotate-secret"

  policy = <<-EOT
    path "kv/subkeys/services/backup-health" {
      capabilities = ["read"]
    }
    path "kv/data/services/backup-health" {
      capabilities = ["create", "update"]
    }
    path "kv/subkeys/services/llm-gateway-coder" {
      capabilities = ["read"]
    }
    path "kv/data/services/llm-gateway-coder" {
      capabilities = ["create"]
    }
    path "kv/subkeys/services/llm-gateway" {
      capabilities = ["read"]
    }
    path "kv/data/services/llm-gateway" {
      capabilities = ["patch"]
    }
    path "kv/subkeys/services/hippocampus" {
      capabilities = ["read"]
    }
    path "kv/data/services/hippocampus" {
      capabilities = ["patch"]
    }
  EOT
}

resource "vault_jwt_auth_backend_role" "rotate_secret_plan" {
  backend           = vault_jwt_auth_backend.github.path
  role_name         = "rotate-secret-plan"
  role_type         = "jwt"
  user_claim        = "actor"
  claim_mappings    = local.github_run_claims
  bound_audiences   = [var.github_oidc_audience]
  bound_claims_type = "string"
  bound_claims = {
    repository   = var.github_repo
    ref          = "refs/heads/main"
    event_name   = "workflow_dispatch"
    workflow_ref = "${var.github_repo}/.github/workflows/rotate-secret.yml@refs/heads/main"
  }
  token_policies = [vault_policy.rotate_secret_plan.name]
  token_ttl      = 600
  token_max_ttl  = 600
}

resource "vault_jwt_auth_backend_role" "rotate_secret" {
  backend           = vault_jwt_auth_backend.github.path
  role_name         = "rotate-secret"
  role_type         = "jwt"
  user_claim        = "actor"
  claim_mappings    = local.github_run_claims
  bound_audiences   = [var.github_oidc_audience]
  bound_claims_type = "string"
  bound_claims = {
    repository   = var.github_repo
    ref          = "refs/heads/main"
    event_name   = "workflow_dispatch"
    environment  = "lab-write"
    workflow_ref = "${var.github_repo}/.github/workflows/rotate-secret.yml@refs/heads/main"
  }
  token_policies = [vault_policy.rotate_secret.name]
  token_ttl      = 600
  token_max_ttl  = 600
}
