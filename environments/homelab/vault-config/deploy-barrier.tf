# barrier deploy by CI (PET-1280). Names follow deploy-barrier, so the protected apply guard accepts them
# (scripts/vault-config-guard.py: KV_READS, ROLE_PINS and SSH_SIGNERS_OWN each carry one row for deploy-barrier).
# Scaffolded by scripts/new-service.py from the identity that Claude's home uses (PET-1152).
#
# The app repo's deploy.yml mints this role through GitHub OIDC, reads the service's secrets, signs a
# 30-minute SSH certificate for the deploy-barrier principal and runs services/configure-barrier.yml
# against LXC 225. workflow_ref pins deploy.yml, the only workflow that mints this role. Only
# 225 lists the principal in root's principals file (access/ssh-ca-barrier-225.yml).

variable "barrier_repo" {
  description = "owner/repo whose CD mints the deploy-barrier JWT role."
  type        = string
  default     = "PeteDio-Labs/reflex"
}

resource "vault_policy" "deploy_barrier" {
  name = "deploy-barrier"

  # The provider defaults an omitted allow_overwrite to true and plans it unknown on a create, which the
  # protected apply guard refuses: a create must never overwrite a live policy of the same name.
  allow_overwrite = false

  policy = <<-EOT
    path "kv/data/services/barrier" {
      capabilities = ["read"]
    }

    path "kv/data/services/barrier-grants" {
      capabilities = ["read"]
    }

    path "${vault_mount.ssh_client_signer.path}/sign/${vault_ssh_secret_backend_role.deploy_barrier.name}" {
      capabilities = ["update"]
    }
  EOT
}

resource "vault_jwt_auth_backend_role" "deploy_barrier" {
  backend           = vault_jwt_auth_backend.github.path
  role_name         = "deploy-barrier"
  role_type         = "jwt"
  user_claim        = "actor"
  claim_mappings    = local.github_run_claims
  bound_audiences   = [var.github_oidc_audience]
  bound_claims_type = "string"
  bound_claims = {
    repository   = var.barrier_repo
    ref          = "refs/heads/main"
    event_name   = "push,workflow_dispatch"
    workflow_ref = "${var.barrier_repo}/.github/workflows/deploy.yml@refs/heads/main"
  }
  token_policies = [vault_policy.deploy_barrier.name]
  token_ttl      = 900
  token_max_ttl  = 900
}

resource "vault_ssh_secret_backend_role" "deploy_barrier" {
  backend  = vault_mount.ssh_client_signer.path
  name     = "deploy-barrier"
  key_type = "ca"

  depends_on = [vault_policy.breakglass_247]

  allow_user_certificates = true
  allowed_users           = "deploy-barrier"
  default_user            = "deploy-barrier"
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
