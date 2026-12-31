# Authentik sign-in for Vault's web page and CLI (PET-946).
#
# Pedro signs in to Vault's page through Authentik and gets a token with two policies. `keys-list`
# (keys.tf) lists and reads the metadata under kv/callers/edge, which holds no secret value.
# `pedro-intake`, below, writes the records where he types a vendor's key, and reads none of them.
# The root token stays the break-glass login. This role never grants root, and it never reads a
# kv/data path. Widen a policy in its own PR if the page needs more.
#
# This file mounts the method and declares the role. It holds no client secret, so none reaches
# state: scripts/seed-vault-oidc.sh writes auth/oidc/config (discovery URL, client id and secret)
# from the hand-created Authentik "vault" application.
#
# ⚠ THE FIRST APPLY OF THIS FILE IS PEDRO'S. The gated vault-config-apply path writes only
# deploy-*, plane-ci and secrets-register names, so this applies through
# scripts/apply-vault-config.sh on the Mac.
resource "vault_auth_backend" "oidc" {
  type = "oidc"
  path = "oidc"

  tune {
    default_lease_ttl = "1h"
    max_lease_ttl     = "4h"
  }
}

# Where Pedro types a key a vendor made, in Vault's own web form (PET-1355). Write only: no read,
# list or delete. Each path is a record that holds that key and nothing else, because a save without
# read replaces the whole record. docs/runbooks/vault-web-signin.md, "Type in a vendor key".
resource "vault_policy" "pedro_intake" {
  name = "pedro-intake"

  policy = <<-EOT
    path "kv/data/services/kuma-email" {
      capabilities = ["create", "update"]
    }
    path "kv/data/services/synapse-bot" {
      capabilities = ["create", "update"]
    }
  EOT
}

# One role, bound to Pedro's verified Authentik email. A second person needs a second role.
resource "vault_jwt_auth_backend_role" "pedro_oidc" {
  backend   = vault_auth_backend.oidc.path
  role_name = "pedro"
  role_type = "oidc"

  user_claim   = "email"
  bound_claims = { email = "pedelgadillo@gmail.com" }

  # The id_token must be issued for Vault's own Authentik client (PET-1015). The value is the
  # public client ID of the "vault" application, as Vault's auth_url endpoint returns it. If that
  # application is recreated, run scripts/seed-vault-oidc.sh and change this line in the same step,
  # or every Authentik sign-in fails. The root token and the break-glass login are unaffected.
  bound_audiences = ["u6nzk6slL0FU2oZZZAI4KEAt9uDCf6cJ5Q8Imk3D"]
  oidc_scopes     = ["openid", "email", "profile"]

  allowed_redirect_uris = [
    "https://192.168.50.223:8200/ui/vault/auth/oidc/oidc/callback",
    "https://secrets.pdlab.dev/ui/vault/auth/oidc/oidc/callback",
    "http://localhost:8250/oidc/callback",
  ]

  token_policies = [vault_policy.keys_list.name, vault_policy.pedro_intake.name]
  token_ttl      = 3600
  token_max_ttl  = 14400
}

# Every sign-in on the oidc/ mount asks for the same TOTP code as the break-glass login (PET-1017).
# A web UI test and a CLI test on Vault 2.0.1 on 2026-12-08 showed both enforce it, so Login MFA
# does not skip on a UI OIDC sign-in. scripts/seed-oidc-totp-pedro.sh enrols Pedro's entity on
# the method. The method has no secret in this file, so state holds none.
resource "vault_identity_mfa_login_enforcement" "oidc_totp" {
  name                  = "oidc-totp"
  mfa_method_ids        = [vault_identity_mfa_totp.breakglass.method_id]
  auth_method_accessors = [vault_auth_backend.oidc.accessor]
}
