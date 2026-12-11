# Rate limits for Vault's public name (PET-947). Quotas count requests per client address, and the
# listener trusts X-Forwarded-For from loopback (ansible/playbooks/templates/vault.hcl.j2), so each
# visitor of secrets.pdlab.dev counts on their own.
#
# Two quotas. The first caps every path, so a script that hammers the page runs into it. The second
# is tighter on the login mount, where a guessed or replayed callback does its work. block_interval
# holds a client that goes over for that long, so a loop does not retry at the limit.
#
# ⚠ Applies through scripts/apply-vault-config.sh on the Mac, like every file here that is not a
# deploy-* policy.
resource "vault_quota_rate_limit" "global" {
  name           = "public-global"
  rate           = 50
  interval       = 1
  block_interval = 30
}

resource "vault_quota_rate_limit" "oidc_login" {
  name           = "public-oidc-login"
  path           = "auth/oidc/"
  rate           = 5
  interval       = 10
  block_interval = 120
}
