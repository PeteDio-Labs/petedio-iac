# Rotate a key a vendor mints

A vendor key starts in the vendor's console, so a person in a browser makes it. This page lists
each one, where you make it, and what carries it into the lab (`PET-1026`).

For a token the lab mints for itself, see [secret-rotation.md](secret-rotation.md).

## The steps, for every vendor key

1. **Mint** the replacement in the vendor's console, with the scopes in the table. Keep the old
   key live.
2. **Place** it with the seed script in the table. Each script probes the key's scopes, writes
   Vault with check-and-set and reads back lengths only. Run it only on Pedro's word (`PET-511`).
3. **Deploy** each consumer, so hosts take the new key.
4. **Prove** the consumer works with the new key.
5. **Revoke** the old key in the vendor's console. Do this last.
6. **Record** the vendor's expiry date in `secrets/register.yml` when the key has one.

## The keys

| Record | Vendor and where you mint it | Scopes | Seed script |
|---|---|---|---|
| `kv/iac/cloudflare` | Cloudflare dashboard, My Profile, API Tokens | What Terraform's Cloudflare resources need | Set by hand; no script yet |
| `kv/services/cloudflare` | Cloudflare Zero Trust, Networks, Tunnels | The tunnel's own token | `scripts/vault-seed.sh` |
| `kv/services/keys-cloudflare` | Cloudflare dashboard, API Tokens | Access: Service Tokens, Edit | `scripts/seed-keys-cloudflare.sh` |
| `kv/services/cloudflare-logs` | Cloudflare dashboard, API Tokens | Account, Access: Audit Logs, Read | `scripts/seed-cloudflare-logs.sh --rotate` |
| `kv/services/mcp-portal-sync` | Cloudflare dashboard, API Tokens | Account, MCP Portals, Edit | `scripts/seed-mcp-portal-sync.sh --rotate` |
| `kv/services/failover-dns` | Cloudflare dashboard, API Tokens | Zone, DNS, Edit on `pdlab.dev` only | `scripts/seed-failover-dns.sh --rotate` |
| `kv/services/anthropic` | Anthropic Console, the lab workspace | One API key | `scripts/seed-llm-gateway-anthropic.sh --key-only` |
| `kv/iac/proxmox` | Proxmox UI, Datacenter, Permissions, API Tokens | The Terraform token | `scripts/vault-seed.sh` |
| `kv/services/claude-ops-github`, `claude-code-push`, `claude-vault-push`, `codex-review-app`, `staging-app`, `tracker-app` | GitHub, the App's settings page, Private keys | The App's own permissions | The matching `scripts/seed-*-app*.sh` |
| `kv/services/pete-bot` (`discord_token`, `desk_app_pem`) | Discord Developer Portal; GitHub App settings | Bot token; the merge desk App key | `scripts/seed-pete-bot-vault.sh`, `scripts/seed-pete-bot-desk-app.sh` |
| `kv/services/lab-watchdog` | Discord Developer Portal | Bot token | `scripts/seed-watchdog-discord.sh` |
| `kv/services/plane`, `plane-tom`, `plane-sonia`, `plane-claude`, `codex-plane`, `lab-agent-plane` | Plane, Profile, Personal Access Tokens | One member's token | `scripts/seed-plane-member-pat.sh`, `scripts/seed-codex-plane-token.sh`, `scripts/seed-lab-agent-plane.sh` |
| `kv/services/aws-ci/*`, `aws-portfolio-plan`, `portfolio-deploy`, `aws-watchdog`, `authentik-standby` | AWS IAM. The script makes the key by API, so no console step | One IAM user's access key | `scripts/seed-aws-ci.sh --rotate`, `scripts/seed-aws-portfolio-plan.sh --rotate`, `scripts/portfolio-deploy-key.sh --rotate --vault`, `scripts/seed-aws-watchdog-vault.sh`, `scripts/seed-authentik-standby.sh --rotate` |

The register (`secrets/register.yml`) is the source for each record's owner and expiry. This
table adds where the key is made. `kv/iac/github-runner-pat` and `kv/services/tailscale` have no
recorded script; record one when you next rotate them.

## What still needs the Mac, and what would remove it

Step 2 runs on the Mac, because each seed script writes Vault with the root token.

| Kind | What would remove the Mac step |
|---|---|
| AWS IAM keys | A rotation role in AWS that the runner assumes by OIDC, so `rotate-secret.yml` could make and delete the key by API |
| Keys you paste (Cloudflare, Anthropic, GitHub App, Discord, Plane) | An inbox: you paste the new key into one Vault record in the Vault web UI, and a tapped workflow probes its scopes and moves it to its record. The workflow would never print it |

Neither is built.
