# claude-ops-reissue: the tapped workflow that re-issues claude-ops's Vault token on 247 with
# no Mac step (.github/workflows/reissue-claude-ops-token.yml).
#
# WHY. The claude-ops token has a 90-day cap, and only scripts/seed-claude-ops-vault-token.sh
# could replace it: a Mac session with the admin token and SSH to pve03. On 2026-12-10 the
# token had 20 days left, and the re-issue waited on a Mac session.
#
# HOW. The workflow mints a token against the claude-ops token role and writes it to one KV
# path, kv/handoff/claude-ops-token. The claude-ops policy reads that path, so the daily
# claude-ops-vault-renew timer on 247 picks the token up with the token it already holds.
# Nothing connects to 247, and no SSH key is involved.
#
# WHAT THE GRANT CAN DO. Mint a token that holds the claude-ops policy, capped at 90 days, and
# write the handoff path. It cannot read the token in the handoff path back, read any other secret, mint any
# other token, or mint a claude-ops token without the cap:
#   * allowed_parameters admits one parameter with one value, explicit_max_ttl = "2160h", and
#     required_parameters makes it mandatory. Vault 2.0.1 mints a role token with NO cap when
#     the request names none, whatever the role's token_explicit_max_ttl says (PET-561, and
#     proved again on a 2.0.1 dev server for this change). So the cap is a policy rule here,
#     not a habit of the script.
#   * the role's allowed_policies refuses every policy but claude-ops.
# A holder of this role's token gets what claude-ops already has, and nothing above it.
#
# WHO CAN READ THE HANDOFF PATH. claude-ops (the token's own holder), the break-glass policy
# (kv/data/*) and root. The ansible AppRole reads kv/services/* and kv/iac/*, which is why the
# path sits under kv/handoff/ and not under either of those.
#
# ⚠ THE FIRST APPLY OF THIS FILE IS PEDRO'S. scripts/vault-config-guard.py refuses a policy
# that touches auth/token, and it refuses any change to the claude-ops policy, so this file
# and the claude-ops change in policies.tf apply through scripts/apply-vault-config.sh.
resource "vault_policy" "claude_ops_reissue" {
  name = "claude-ops-reissue"

  policy = <<-EOT
    path "auth/token/create/claude-ops" {
      capabilities        = ["update"]
      required_parameters = ["explicit_max_ttl"]
      allowed_parameters = {
        "explicit_max_ttl" = ["2160h"]
      }
    }

    path "kv/data/handoff/claude-ops-token" {
      capabilities = ["create", "update"]
    }

    # read: the run carries the two earlier re-issues' accessors and expiries forward, so the
    # nightly register can tell which token 247 holds. Metadata holds no token.
    path "kv/metadata/handoff/claude-ops-token" {
      capabilities = ["create", "update", "read"]
    }
  EOT
}

# The environment claim makes Pedro's tap a Vault requirement, not only a GitHub one.
resource "vault_jwt_auth_backend_role" "claude_ops_reissue" {
  backend           = vault_jwt_auth_backend.github.path
  role_name         = "claude-ops-reissue"
  role_type         = "jwt"
  user_claim        = "actor"
  bound_audiences   = [var.github_oidc_audience]
  bound_claims_type = "string"
  bound_claims = {
    repository   = var.github_repo
    ref          = "refs/heads/main"
    event_name   = "workflow_dispatch"
    environment  = "lab-write"
    workflow_ref = "${var.github_repo}/.github/workflows/reissue-claude-ops-token.yml@refs/heads/main"
  }
  token_policies = [vault_policy.claude_ops_reissue.name]
  token_ttl      = 300
  token_max_ttl  = 300
}
