# A narrow read policy for the Mac's host steps, so a step no longer needs the root token
# (PET-1060, the 2026-12-16 root-token pages).
#
# `mac-code-ide` reads the one secret that scripts/deploy-code-ide-251.sh reads, and nothing else.
# scripts/mint-mac-step-token.sh mints a short-lived token that carries this policy. The policy
# has no write, list or kv/admin access. It applies through the protected apply
# (vault-config-protected-apply.yml, one tap on the vault-admin environment). The plain gated apply
# (vault-config-apply.yml) refuses this name, so it needs no Mac apply but does need that tap.
# scripts/test-vault-config-guard-protected.py proves the guard accepts it.
#
# Add one policy per step here, in its own PR. Do not widen this one.
resource "vault_policy" "mac_code_ide" {
  name = "mac-code-ide"

  # The provider defaults an omitted allow_overwrite to true and plans it unknown on a create, which the
  # protected apply guard refuses: a create must never overwrite a live policy of the same name.
  allow_overwrite = false

  policy = <<-EOT
    path "kv/data/coding-interview/deploy-key" {
      capabilities = ["read"]
    }
  EOT
}

# `mac-llm-gateway-coder` reads kv/services/llm-gateway-coder (data and metadata), so the Mac can prove the gateway's coder
# route without a root change token (PET-1082, CHG-0002, Pedro's pick on 2026-12-21). That path holds the Qwen Code CLI's
# bearer and nothing else. It has no write, list or other path, and it does not reach kv/services/llm-gateway, which holds
# the ask token and the gateway's Vault login. scripts/mint-mac-step-token.sh gateway mints a short-lived token with it.
resource "vault_policy" "mac_llm_gateway_coder" {
  name = "mac-llm-gateway-coder"

  allow_overwrite = false

  policy = <<-EOT
    path "kv/data/services/llm-gateway-coder" {
      capabilities = ["read"]
    }
    path "kv/metadata/services/llm-gateway-coder" {
      capabilities = ["read"]
    }
  EOT
}
