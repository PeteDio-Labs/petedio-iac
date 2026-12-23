# deploy-offsite-watchdog: what deploy-offsite-watchdog.yml may read (PET-1004).
#
# The workflow applies environments/offsite-watchdog, the AWS Lambda that watches the lab from
# outside. Before it, that root had only a hand apply from claude-247, so a change to the function
# (the daily "alive" line, removed from the code on 2026-12-11) sat unshipped.
#
# The role is bound to the `lab-write` environment, so Vault refuses it until Pedro taps the job. It
# reads two paths:
#   kv/services/aws-watchdog  the watchdog apply user's AWS key and the Discord fields. The root's
#                             own Vault provider reads it during the apply.
#   kv/services/aws-ci/offsite-watchdog-apply
#                             a MinIO service account that reads and writes tfstate/offsite-watchdog/*
#                             only, minted by scripts/seed-offsite-watchdog-state.sh. The shared
#                             kv/iac/minio key can write any root's state, and the gated apply
#                             refuses to grant it.
# The tap and the plan guard in scripts/offsite-watchdog-apply.sh (a Lambda code update and nothing
# else) hold the rest.
resource "vault_policy" "deploy_offsite_watchdog" {
  name = "deploy-offsite-watchdog"

  # The provider defaults an omitted allow_overwrite to true and plans it unknown on a create, which the
  # protected apply guard refuses: a create must never overwrite a live policy of the same name.
  allow_overwrite = false

  policy = <<-EOT
    path "kv/data/services/aws-watchdog" {
      capabilities = ["read"]
    }
    path "kv/data/services/aws-ci/offsite-watchdog-apply" {
      capabilities = ["read"]
    }
  EOT
}

resource "vault_jwt_auth_backend_role" "deploy_offsite_watchdog" {
  backend           = vault_jwt_auth_backend.github.path
  role_name         = "deploy-offsite-watchdog"
  role_type         = "jwt"
  user_claim        = "actor"
  claim_mappings    = local.github_run_claims
  bound_audiences   = [var.github_oidc_audience]
  bound_claims_type = "string"
  bound_claims = {
    repository   = var.github_repo
    ref          = "refs/heads/main"
    event_name   = "workflow_dispatch"
    workflow_ref = "${var.github_repo}/.github/workflows/deploy-offsite-watchdog.yml@refs/heads/main"
    environment  = "lab-write"
  }
  token_policies = [vault_policy.deploy_offsite_watchdog.name]
  token_ttl      = 900
  token_max_ttl  = 900
}
