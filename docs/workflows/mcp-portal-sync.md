# mcp-portal-sync

Source: `.github/workflows/mcp-portal-sync.yml`

| | |
|---|---|
| **Trigger** | Each hour at minute 23, when the repository variable `MCP_PORTAL_SYNC_SCHEDULE` is `on`. `workflow_dispatch` with `mode` (`sync` or `check`), `servers` (comma list from `lab`, `plane`, `media`), `expect` (like `lab:get_glance`) and `pet`. |
| **Runner** | Self-hosted runner on the LAN (LXC 232 or 233, label `[self-hosted, linux, x64, homelab]`) |
| **Touches** | Asks Cloudflare to read each MCP server's tool list again, so the portal at `mcp.pdlab.dev` serves the tools the server has. `check` only reads the stored state. |
| **Vault** | `deploy-mcp-portal-sync` reads `kv/data/services/mcp-portal-sync` only: a Cloudflare token with Account > MCP Portals > Edit, plus the account id. |
| **Secrets** | None in Actions. |
| **Gates** | <br>• No approval: a sync adds or removes no server and changes no policy.<br>• Only `main`, this file and the `schedule` and `workflow_dispatch` events mint the role (`vault-config/mcp-portal-sync.tf`).<br>• `scripts/mcp-portal-sync.py` prints server ids, states, times, counts, tool names and Cloudflare's error text, cut and reduced to printable ASCII. It never prints the token or the account id.<br>• A server that is not `ready`, has a sign-in state other than `not_required` or `connected`, has no tools or lacks an expected tool makes the run exit 1. A sync also fails when it leaves an error or no sync time from that run. |
| **Run it** | `gh workflow run mcp-portal-sync.yml --ref main -f mode=sync -f expect=lab:get_glance`. Seed the token first with `scripts/seed-mcp-portal-sync.sh`. After the first green dispatch, set the repository variable `MCP_PORTAL_SYNC_SCHEDULE` to `on` to start the hourly run. |

## Why it exists

The portal serves a stored copy of each server's tools. A tool added to the lab MCP reaches no
connector until Cloudflare syncs that copy. On 2026-12-16 the copy lacked seven tools the lab
server had served for weeks, and the sync was a step in the Zero Trust dashboard.

## Limits

- Nothing sends an alert when an hourly run fails. A red run shows in the Actions list only.
- The response field names come from the Cloudflare Terraform provider and `cloudflare-go`. Prove them with one `check` dispatch before you turn the schedule on.
- The token can also change or delete a portal or a server entry, because Cloudflare files the
  sync call under the same permission. Keep it in Vault only.
- A server whose sign-in went stale needs an administrator to authenticate again in the
  dashboard. The run says so and exits 1.
- A tool that Cloudflare stores after a sync can still be turned off on the portal. Read the
  connector's tool list to prove a tool reached it.
