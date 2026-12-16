# deploy-mcp-portal-sync role → deploy-mcp-portal-sync policy. .github/workflows/mcp-portal-sync.yml
# asks Cloudflare to read each MCP server's tool list again, so a tool added to the lab MCP reaches
# the connector at mcp.pdlab.dev without a dashboard step.
#
# WHAT THE POLICY MAY DO. Read one KV path, kv/data/services/mcp-portal-sync, which holds a
# Cloudflare token with Account > MCP Portals > Edit and the account id. No write, no list, no
# other path. The deploy- prefix lets the gated vault-config apply create both names
# (scripts/vault-config-guard.py, KV_READS).
#
# ⚠ WHAT THE TOKEN COULD DO IN THE WRONG HANDS. MCP Portals Edit can change or delete a portal or
# a server entry, so a holder could point the connector at another upstream. It cannot change an
# Access policy, DNS or a tunnel. The role is bound to this repository, main and the one workflow
# file, and the script sends one fixed POST per server.
#
# ⚠ BOUND TO THE WORKFLOW AND TWO EVENTS: workflow_dispatch and schedule. A push, a pull request
# or another workflow on main mints nothing.
resource "vault_policy" "deploy_mcp_portal_sync" {
  name = "deploy-mcp-portal-sync"

  policy = <<-EOT
    path "kv/data/services/mcp-portal-sync" {
      capabilities = ["read"]
    }
  EOT
}

resource "vault_jwt_auth_backend_role" "deploy_mcp_portal_sync" {
  backend           = vault_jwt_auth_backend.github.path
  role_name         = "deploy-mcp-portal-sync"
  role_type         = "jwt"
  user_claim        = "actor"
  bound_audiences   = [var.github_oidc_audience]
  bound_claims_type = "string"
  bound_claims = {
    repository   = var.github_repo
    ref          = "refs/heads/main"
    event_name   = "schedule,workflow_dispatch"
    workflow_ref = "${var.github_repo}/.github/workflows/mcp-portal-sync.yml@refs/heads/main"
  }
  token_policies = [vault_policy.deploy_mcp_portal_sync.name]
  token_ttl      = 600
  token_max_ttl  = 600
}
