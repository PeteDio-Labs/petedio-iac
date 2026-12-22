# Claude's home deploy by CI (PET-1152, CHG-0005). Names follow deploy-<name>, so the protected apply guard accepts them
# (scripts/vault-config-guard.py: KV_READS, SSH_SIGNERS_OWN, ROLE_PINS each carry one row for deploy-hippocampus).
#
# The hippocampus repo's deploy.yml compiles the binary on the runner, reads the two service tokens
# from kv/services/hippocampus, signs a 30-minute SSH certificate for the deploy-hippocampus principal
# and runs services/configure-hippocampus.yml against LXC 253. workflow_ref pins deploy.yml, the only
# workflow in that repo that mints this role. Only 253 lists the principal in root's principals file
# (access/ssh-ca-hippocampus-253.yml), so the certificate opens that one host.

variable "hippocampus_repo" {
  description = "owner/repo whose CD mints the deploy-hippocampus JWT role (PET-1152)."
  type        = string
  default     = "PeteDio-Labs/hippocampus"
}

resource "vault_policy" "deploy_hippocampus" {
  name = "deploy-hippocampus"

  # The provider defaults an omitted allow_overwrite to true and plans it unknown on a create, which the
  # protected apply guard refuses: a create must never overwrite a live policy of the same name.
  allow_overwrite = false

  policy = <<-EOT
    path "kv/data/services/hippocampus" {
      capabilities = ["read"]
    }

    path "${vault_mount.ssh_client_signer.path}/sign/${vault_ssh_secret_backend_role.deploy_hippocampus.name}" {
      capabilities = ["update"]
    }
  EOT
}

resource "vault_jwt_auth_backend_role" "deploy_hippocampus" {
  backend           = vault_jwt_auth_backend.github.path
  role_name         = "deploy-hippocampus"
  role_type         = "jwt"
  user_claim        = "actor"
  claim_mappings    = local.github_run_claims
  bound_audiences   = [var.github_oidc_audience]
  bound_claims_type = "string"
  bound_claims = {
    repository   = var.hippocampus_repo
    ref          = "refs/heads/main"
    event_name   = "push,workflow_dispatch"
    workflow_ref = "${var.hippocampus_repo}/.github/workflows/deploy.yml@refs/heads/main"
  }
  token_policies = [vault_policy.deploy_hippocampus.name]
  token_ttl      = 900
  token_max_ttl  = 900
}

resource "vault_ssh_secret_backend_role" "deploy_hippocampus" {
  backend  = vault_mount.ssh_client_signer.path
  name     = "deploy-hippocampus"
  key_type = "ca"

  depends_on = [vault_policy.breakglass_247]

  allow_user_certificates = true
  allowed_users           = "deploy-hippocampus"
  default_user            = "deploy-hippocampus"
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
