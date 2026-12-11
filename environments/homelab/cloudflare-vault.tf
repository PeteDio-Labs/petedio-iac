# Vault on its own public name, secrets.pdlab.dev (PET-947).
#
# Pedro's decision (2026-12-08): Vault is public with no Cloudflare Access gate in front. Vault's
# own Authentik sign-in (the OIDC method, scoped to one verified email) is the login, and the
# page has to work without a second login because the OIDC redirect must come back to it.
#
# A dedicated tunnel, not LXC 112. The connector runs on LXC 223 beside Vault, so the origin is
# loopback and the tunnel verifies Vault's certificate: ca_pool names the certificate file Vault
# serves (a public copy at /etc/cloudflared/vault-ca.crt, because the key directory is vault-only), and origin_server_name matches one of its subject alternative names (vault-223). No rule
# sets no_tls_verify. LXC 112 is unmanaged, so nothing here changes it.
#
# Edge denies. A request for an administrative path or a login method this name does not use
# never reaches Vault: the tunnel answers 404. Vault's own policy stays the real check; these
# rules shrink what an anonymous visitor can even ask. The paths Vault's page needs (ui, sys
# health and seal-status, auth/oidc, sys/internal/ui, the token self calls) stay open. A
# rule matches a whole path segment, so sys/seal is denied and sys/seal-status is not. The rule
# is defence in depth: a path it misses still meets Vault's policy.
#
# The name is created last. Nothing resolves until scripts/deploy-vault-tunnel.sh has put the
# tunnel token on LXC 223, which Pedro runs (PET-511). Terraform never holds the token.

locals {
  # Regex, matched against the path by cloudflared. One rule, so the order of the file cannot
  # let a request slip past it.
  vault_edge_deny = join("|", [
    "^/+v1/+auth/+(userpass|approle|jwt-github|token/+(create|create-orphan|renew|revoke|revoke-orphan|tidy))($|/)",
    "^/+v1/+sys/+(init|seal|unseal|step-down|generate-root|generate-recovery-token|rekey|rekey-recovery-key|rotate|raw|storage|replication|audit|config|plugins|quotas|policies|policy|auth|mounts|remount|leases/revoke|leases/revoke-force|leases/revoke-prefix|control-group|namespaces|wrapping/unwrap|license|pprof|metrics|in-flight-req|monitor|host-info)($|/)",
  ])
}

resource "cloudflare_zero_trust_tunnel_cloudflared" "vault" {
  account_id = local.cloudflare_account_id
  name       = "vault"
  config_src = "cloudflare"
}

resource "cloudflare_zero_trust_tunnel_cloudflared_config" "vault" {
  account_id = local.cloudflare_account_id
  tunnel_id  = cloudflare_zero_trust_tunnel_cloudflared.vault.id

  config = {
    ingress = [
      {
        hostname = "secrets.pdlab.dev"
        path     = local.vault_edge_deny
        service  = "http_status:404"
      },
      {
        hostname = "secrets.pdlab.dev"
        service  = "https://127.0.0.1:8200"
        origin_request = {
          ca_pool            = "/etc/cloudflared/vault-ca.crt"
          origin_server_name = "vault-223"
        }
      },
      {
        service = "http_status:404"
      },
    ]
  }
}

resource "cloudflare_dns_record" "vault" {
  zone_id = local.cloudflare_zone_id
  name    = "secrets.pdlab.dev"
  type    = "CNAME"
  content = "${cloudflare_zero_trust_tunnel_cloudflared.vault.id}.cfargotunnel.com"
  proxied = true
  ttl     = 1 # automatic, required when proxied
  comment = "Vault, public, no Access gate; Authentik OIDC is the login (PET-947)."

  # The name never resolves before its ingress rules exist.
  depends_on = [cloudflare_zero_trust_tunnel_cloudflared_config.vault]
}

output "vault_tunnel_id" {
  description = "The vault tunnel. scripts/deploy-vault-tunnel.sh reads its token by this name. It is not a secret."
  value       = cloudflare_zero_trust_tunnel_cloudflared.vault.id
}
