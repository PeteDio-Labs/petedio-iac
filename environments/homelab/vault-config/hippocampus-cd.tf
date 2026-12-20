# Claude's home deploy by CI (PET-1152, CHG-0005). Same shape as search-cd and search-deploy.
#
# The hippocampus repo's deploy.yml compiles the binary on the runner, reads the two service tokens
# from kv/services/hippocampus, signs a 30-minute SSH certificate for the hippocampus-deploy principal
# and runs services/configure-hippocampus.yml against LXC 253. workflow_ref pins deploy.yml, the only
# workflow in that repo that mints this role. Only 253 lists the principal in root's principals file
# (access/configure-ssh-ca-hippocampus-253.yml), so the certificate opens that one host.

variable "hippocampus_repo" {
  description = "owner/repo whose CD mints the hippocampus-cd JWT role (PET-1152)."
  type        = string
  default     = "PeteDio-Labs/hippocampus"
}

resource "vault_policy" "hippocampus_cd" {
  name = "hippocampus-cd"

  policy = <<-EOT
    path "kv/data/services/hippocampus" {
      capabilities = ["read"]
    }

    path "${vault_mount.ssh_client_signer.path}/sign/${vault_ssh_secret_backend_role.hippocampus_deploy.name}" {
      capabilities = ["update"]
    }
  EOT
}

resource "vault_jwt_auth_backend_role" "hippocampus_cd" {
  backend           = vault_jwt_auth_backend.github.path
  role_name         = "hippocampus-cd"
  role_type         = "jwt"
  user_claim        = "actor"
  bound_audiences   = [var.github_oidc_audience]
  bound_claims_type = "string"
  bound_claims = {
    repository   = var.hippocampus_repo
    ref          = "refs/heads/main"
    event_name   = "push,workflow_dispatch"
    workflow_ref = "${var.hippocampus_repo}/.github/workflows/deploy.yml@refs/heads/main"
  }
  token_policies = [vault_policy.hippocampus_cd.name]
  token_ttl      = 900
}

resource "vault_ssh_secret_backend_role" "hippocampus_deploy" {
  backend  = vault_mount.ssh_client_signer.path
  name     = "hippocampus-deploy"
  key_type = "ca"

  depends_on = [vault_policy.breakglass_247]

  allow_user_certificates = true
  allowed_users           = "hippocampus-deploy"
  default_user            = "hippocampus-deploy"
  allow_user_key_ids      = false

  allowed_extensions = ""
  default_extensions = {}

  allowed_critical_options = "petedio-no-overrides"
  default_critical_options = {
    "source-address" = "192.168.50.232/32,192.168.50.233/32"
  }

  ttl     = "1800"
  max_ttl = "1800"

  allowed_user_key_config {
    type    = "ed25519"
    lengths = [0]
  }
}
