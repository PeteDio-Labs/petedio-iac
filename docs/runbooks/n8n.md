# n8n (PET-1272)

n8n: triggers the GPU proposal flow, on `n8n-224` (LXC 224, `192.168.50.224`, pve03).

## How the pieces connect

| Piece | What it does | Where it is declared |
|---|---|---|
| LXC 224 | Debian 13, 2 cores, 2048 MiB, 16 GiB, pve03 | `environments/homelab/n8n.tf`, `pool.tf`, `roles/lxc-features` |
| Service | The `n8nio/n8n` image in Docker, port `5678`, LAN only | `roles/n8n` |
| Data | Database and the generated encryption key in `/opt/n8n/data` | the container's disk |
| Health check | `/healthz` answers `ok` | last task of `roles/n8n/tasks/main.yml` |

## First deploy: operator steps

1. Merge the PR and approve the apply. It creates LXC 224.
2. To set the features, run `ansible-playbook playbooks/proxmox/configure-lxc-features.yml` from the Mac or 247.
3. Restart the container: `pct reboot 224` on pve03. Check with `grep allow_nesting /var/lib/lxc/224/config`.
4. Run `ansible-playbook playbooks/services/configure-n8n.yml`. Run it again and read `changed=0`.
5. Open `http://192.168.50.224:5678` at once and create the owner account. Until then, anyone on the LAN can claim it.

## Tailnet address

n8n is published as `https://n8n.<tailnet>.ts.net` on the tailnet only, with no Funnel.

1. Create the owner account before you join the tailnet. Once joined, ports 5678 and 22 answer on the node's tailnet address, as far as the tailnet policy allows, even without `tailscale serve`.
2. Run the play, then on `n8n-224` run `tailscale up --hostname=n8n --accept-dns=false` and open the login URL it prints.
3. Run the play again. It sets the n8n URL settings and runs `tailscale serve`.
4. In the Tailscale admin console, check that HTTPS certificates are on, and disable key expiry for `n8n`.

## What n8n can reach

Anyone with a login can send requests from this host, so `n8n-egress.service` closes the home network to the container. The internet, DNS and `n8n_egress_allow` stay open. To open one more address, add it there and run the play. The fence filters private addresses only: a public name or the home's public address stays reachable. Do not run `nft flush ruleset` there; if you do, restart `n8n-egress`.

## Review a workflow

n8n's community edition cannot require a review: a member can publish their own workflows. The rule is agreed, not enforced.

1. Build the workflow and leave it unpublished.
2. Send its JSON (menu, **Download**) to a Claude thread. It holds credential names, not values.
3. Publish only after the reply says so. Send it again after a change.

## Operate

- To restart, run `systemctl restart n8n`. To read logs, run `journalctl -u n8n`.
- To upgrade, change `n8n_image` and run the play. Back up `/opt/n8n/data` first: the database migrates forward only.
- The nightly guest backup on pve03 holds the data and the encryption key.
- After the deploy, record the host in `vault/Hosts/hosts-inventory.md` and a host note.

## Connect n8n to the proposal route

n8n calls `POST http://192.168.50.237:3100/v1/proposals` with the body `{"goal": "..."}`. The route drafts and fact-checks a proposal, and files nothing.

1. Run `scripts/seed-llm-proposal-token.sh` from the Mac.
2. Deploy pete-bot, so the gateway reads the token.
3. In n8n, add a Header Auth credential named `Authorization`. To copy its value, run `scripts/seed-llm-proposal-token.sh --copy`.
4. In the HTTP Request node, set a timeout of 300 seconds.

The route answers `429` while a run is in progress.
