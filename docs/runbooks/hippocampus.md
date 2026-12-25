# hippocampus (PET-1152)

Claude's home: journal, notes and nightly tidy, on `hippocampus-253` (LXC 253, `192.168.50.253`, pve03).

Hippocampus holds Claude's append-only journal and its notes, and a nightly tidy asks Qwen through Thalamus to write a caught-up digest. The app lives in the `hippocampus` repo (CHG-0005).

## How the pieces connect

| Piece | What it does | Where it is declared |
|---|---|---|
| LXC 253 | Debian 13, 1 cores, 1024 MiB, 8 GiB, pve03 | `environments/homelab/hippocampus.tf`, `pool.tf`, `roles/lxc-features` |
| Service | one Bun binary under systemd on port `8530`, bearer tokens, data in `/opt/hippocampus/data` | `roles/hippocampus` |
| Health check | Requires the health route to return `journal, notes` as true | last tasks of `roles/hippocampus/tasks/main.yml` |

## First deploy: operator steps

1. Merge the PR. The apply on merge creates LXC 253 with no approval, because the plan removes nothing and the `lab-write` wait covers removals only. The new container runs nothing until the play.
2. Trust the CA: dispatch `lab-action.yml` with `playbook_check`, then `playbook_apply`, on
   `access/ssh-ca-hippocampus-253.yml`. The apply waits for the `lab-write` tap. The container needs no
   features and no restart: the unit uses no mount-namespace sandboxing.
3. Apply `vault-config` through the protected apply, for `vault-config/hippocampus-cd.tf` (JWT role, policy, SSH signing role).
4. Pedro runs `scripts/seed-hippocampus-vault.sh create`. It mints both tokens in one check-and-set write.
5. The hippocampus repo's `deploy.yml` builds the binary on the runner, signs a `deploy-hippocampus` certificate and runs
   `services/configure-hippocampus.yml`. It needs no tap and no Mac. Run it a second time and read `changed=0`.
   `scripts/deploy-hippocampus.sh` stays as the by-hand fallback.

## Prove it

- Append one journal entry with `token_claude`, read it back, and read `/health` for `journal` and `notes` both true. A refused entry containing a fake token pattern proves the scrubber.
- The play ends on the health check. A flag that is false or missing fails the play.

## Operate

- Restart: `systemctl restart hippocampus` in the container. Upgrade: the app repo's deploy replaces the binary.
- Rotate: `scripts/seed-hippocampus-vault.sh rotate`, then `scripts/deploy-hippocampus.sh`, then hand the lab MCP its new token.
- Roll back: redeploy the earlier commit from the app repo. The data directory is not touched, and the container is in the nightly `vzdump`.
- The tidy stays off while `hippocampus_thalamus_url` is blank. Thalamus on 237 admits only the addresses in its allowlist, and 253 is not on it.
- After the deploy, record the host in `vault/Hosts/hosts-inventory.md` and a host note.
