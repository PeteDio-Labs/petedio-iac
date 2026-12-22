# Otto's scoped Vault read access (PET-1228, CHG-0002).
#
# Otto is the Claude session on Pete-AI (192.168.50.182), Pedro's Windows laptop. It holds no Vault
# login, so two host steps stopped on 2026-12-21: PET-1211 needs the gateway bearer and PET-1082 needs
# the Qwen Code bearer. This role gives Otto a login that reads those two bearers and nothing else.
#
# Scope, by path:
#   kv/services/llm-gateway-coder           the Qwen Code bearer (field token), seeded by seed-llm-gateway-coder.sh
#   kv/callers/internal/llm-gateway-shared  the gateway bearer pete-bot uses (field token), written by keys.yml
# Both are read only, with their metadata. The policy has no write, no list and no kv/admin. It leaves out
# kv/services/llm-gateway, which holds the gateway's own Vault login.
#
# The role is pinned to the laptop's /32 for the secret_id and for every token, so a secret_id copied off the
# laptop logs in nowhere else. A secret_id lives var.approle_secret_id_ttl. scripts/seed-otto-approle.sh mints
# one, delivers it to the laptop and proves the login. Pedro runs it. No session places the credential.
#
# Order: apply this through the protected apply (one tap on vault-admin), then run the seed script.
resource "vault_policy" "otto_pete_ai" {
  name = "otto-pete-ai"

  allow_overwrite = false

  policy = <<-EOT
    path "kv/data/services/llm-gateway-coder" {
      capabilities = ["read"]
    }
    path "kv/metadata/services/llm-gateway-coder" {
      capabilities = ["read"]
    }
    path "kv/data/callers/internal/llm-gateway-shared" {
      capabilities = ["read"]
    }
    path "kv/metadata/callers/internal/llm-gateway-shared" {
      capabilities = ["read"]
    }
  EOT
}

resource "vault_approle_auth_backend_role" "otto_pete_ai" {
  backend               = vault_auth_backend.approle.path
  role_name             = "otto-pete-ai"
  token_policies        = [vault_policy.otto_pete_ai.name]
  token_ttl             = 600
  token_max_ttl         = 1800
  secret_id_ttl         = var.approle_secret_id_ttl
  secret_id_bound_cidrs = ["192.168.50.182/32"]
  token_bound_cidrs     = ["192.168.50.182/32"]
}
