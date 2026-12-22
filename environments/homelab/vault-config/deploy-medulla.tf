# medulla deploy by CI (PET-1203). Names follow deploy-medulla, so the protected apply guard accepts them
# (scripts/vault-config-guard.py: KV_READS, ROLE_PINS and SSH_SIGNERS_OWN each carry one row for deploy-medulla).
# Modelled on the identity that Claude's home uses (PET-1152).
#
# The app repo's deploy.yml mints this role through GitHub OIDC, reads the service's secrets, signs a
# 30-minute SSH certificate for the deploy-medulla principal and runs services/configure-medulla.yml
# against LXC 254. workflow_ref pins deploy.yml, the only workflow that mints this role. Only
# 254 lists the principal in root's principals file (access/ssh-ca-medulla-254.yml).

variable "medulla_repo" {
  description = "owner/repo whose CD mints the deploy-medulla JWT role."
  type        = string
  default     = "PeteDio-Labs/medulla"
}

resource "vault_policy" "deploy_medulla" {
  name = "deploy-medulla"

  # The provider defaults an omitted allow_overwrite to true and plans it unknown on a create, which the
  # protected apply guard refuses: a create must never overwrite a live policy of the same name.
  allow_overwrite = false

  policy = <<-EOT
    path "${vault_mount.ssh_client_signer.path}/sign/${vault_ssh_secret_backend_role.deploy_medulla.name}" {
      capabilities = ["update"]
    }
  EOT
}

resource "vault_jwt_auth_backend_role" "deploy_medulla" {
  backend           = vault_jwt_auth_backend.github.path
  role_name         = "deploy-medulla"
  role_type         = "jwt"
  user_claim        = "actor"
  claim_mappings    = local.github_run_claims
  bound_audiences   = [var.github_oidc_audience]
  bound_claims_type = "string"
  bound_claims = {
    repository   = var.medulla_repo
    ref          = "refs/heads/main"
    event_name   = "push,workflow_dispatch"
    workflow_ref = "${var.medulla_repo}/.github/workflows/deploy.yml@refs/heads/main"
  }
  token_policies = [vault_policy.deploy_medulla.name]
  token_ttl      = 900
  token_max_ttl  = 900
}

resource "vault_ssh_secret_backend_role" "deploy_medulla" {
  backend  = vault_mount.ssh_client_signer.path
  name     = "deploy-medulla"
  key_type = "ca"

  depends_on = [vault_policy.breakglass_247]

  allow_user_certificates = true
  allowed_users           = "deploy-medulla"
  default_user            = "deploy-medulla"
  allow_user_key_ids      = false

  allowed_extensions = ""
  default_extensions = {}

  allowed_critical_options = "petedio-no-overrides"
  default_critical_options = {
    "source-address" = "192.168.50.232/32,192.168.50.233/32"
  }

  ttl     = "1800"
  max_ttl = "1800"

  # The provider plans these as unknown on a create, which the protected apply guard refuses.
  # Each is set to a value the guard reads: the default signer, the 30 second backdate, and the
  # templating flag off. port is left unset: the provider plans it unknown and the guard ignores it for a ca role.
  algorithm_signer         = "default"
  not_before_duration      = "30"
  allowed_domains_template = false

  allowed_user_key_config {
    type    = "ed25519"
    lengths = [0]
  }
}
