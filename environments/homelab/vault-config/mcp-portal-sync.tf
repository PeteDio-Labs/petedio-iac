# The MCP portal sync's two readers. Each asks Cloudflare to read an MCP server's tool list again,
# so a tool added to the lab MCP reaches the connector at mcp.pdlab.dev without a dashboard step.
#
#   deploy-mcp-portal-sync         this repository's mcp-portal-sync.yml, on dispatch (any server)
#   deploy-mcp-portal-sync-reflex  pete-bot's mcp-portal-sync.yml, which runs after each pete-bot
#                                  deploy succeeds (Pedro, 2026-12-16). No GitHub token crosses
#                                  repositories: pete-bot's own workflow signs in to Vault.
#
# Two roles and two policies, because the guard lets a role attach the policy of its own name only.
#
# WHAT THE POLICY MAY DO. Read one KV path, kv/data/services/mcp-portal-sync, which holds a
# Cloudflare token with Account > MCP Portals > Edit and the account id. No write, no list, no
# other path. The deploy- prefix lets the gated vault-config apply create both names
# (scripts/vault-config-guard.py, KV_READS).
#
# ⚠ WHAT THE TOKEN COULD DO IN THE WRONG HANDS. MCP Portals Edit can change or delete a portal or
# a server entry, so a holder could point the connector at another upstream. It cannot change an
# Access policy, DNS or a tunnel. Each role is bound to one repository, main and one workflow
# file, and the script sends one fixed POST per server.
#
# ⚠ BOUND TO THE WORKFLOW AND ITS EVENTS. The iac role mints on workflow_dispatch only. The
# pete-bot role mints on workflow_run (a finished deploy) and workflow_dispatch. A push, a pull
# request or another workflow on main mints nothing.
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
  claim_mappings    = local.github_run_claims
  bound_audiences   = [var.github_oidc_audience]
  bound_claims_type = "string"
  bound_claims = {
    repository   = var.github_repo
    ref          = "refs/heads/main"
    event_name   = "workflow_dispatch"
    workflow_ref = "${var.github_repo}/.github/workflows/mcp-portal-sync.yml@refs/heads/main"
  }
  token_policies = [vault_policy.deploy_mcp_portal_sync.name]
  token_ttl      = 600
  token_max_ttl  = 600
}

resource "vault_policy" "deploy_mcp_portal_sync_reflex" {
  name = "deploy-mcp-portal-sync-reflex"

  policy = <<-EOT
    path "kv/data/services/mcp-portal-sync" {
      capabilities = ["read"]
    }
  EOT
}

# pete-bot is not in the guard's default repository list, so the guard pins this one role to it
# (scripts/vault-config-guard.py, ROLE_PINS). A workflow_run workflow always runs the default
# branch's copy of its file, so ref and workflow_ref hold for it as they do for a dispatch.
resource "vault_jwt_auth_backend_role" "deploy_mcp_portal_sync_reflex" {
  backend           = vault_jwt_auth_backend.github.path
  role_name         = "deploy-mcp-portal-sync-reflex"
  role_type         = "jwt"
  user_claim        = "actor"
  claim_mappings    = local.github_run_claims
  bound_audiences   = [var.github_oidc_audience]
  bound_claims_type = "string"
  bound_claims = {
    repository   = var.pete_bot_repo
    ref          = "refs/heads/main"
    event_name   = "workflow_run,workflow_dispatch"
    workflow_ref = "${var.pete_bot_repo}/.github/workflows/mcp-portal-sync.yml@refs/heads/main"
  }
  token_policies = [vault_policy.deploy_mcp_portal_sync_reflex.name]
  token_ttl      = 600
  token_max_ttl  = 600
}
