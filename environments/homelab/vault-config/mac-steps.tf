# A narrow read policy for the Mac's host steps, so a step no longer needs the root token
# (PET-1060, the 2026-12-16 root-token pages).
#
# `mac-code-ide` reads the one secret that scripts/deploy-code-ide-251.sh reads, and nothing else.
# scripts/mint-mac-step-token.sh mints a short-lived token that carries this policy. The policy
# has no write, list or kv/admin access, so the vault-config guard accepts it through the gated
# apply: it needs no Mac apply of its own.
#
# Add one policy per step here, in its own PR. Do not widen this one.
resource "vault_policy" "mac_code_ide" {
  name = "mac-code-ide"

  policy = <<-EOT
    path "kv/data/coding-interview/deploy-key" {
      capabilities = ["read"]
    }
  EOT
}
