# barrier (PET-1280)

Barrier is the read-only door for an agent's key, on `barrier-225` (LXC 225, `192.168.50.225`, pve03).
The agent holds one key. Barrier holds the service logins and offers only the tools the permission list
grants. The code is `src/barrier/` in `PeteDio-Labs/reflex`.

## How the pieces connect

| Piece | What it does | Where it is declared |
|---|---|---|
| LXC 225 | Debian 13, 1 core, 512 MiB, 8 GiB, pve03 | `environments/homelab/barrier.tf`, `pool.tf`, `roles/lxc-features` |
| Service | Listens on `127.0.0.1:3021` | `roles/barrier` |
| Tailnet | `tailscale serve` publishes HTTPS on the tailnet and forwards to the service. Nothing on the LAN can reach port 3021. A tailnet device also reaches ports 3021 and 22 on the node address, as far as the tailnet policy allows; both still need a key. | `roles/barrier`, userspace networking |
| Secrets | `kv/services/barrier`: `muse_token`, `mtrace_token`, `grants`, and one optional login per other service | `scripts/seed-barrier.sh` |
| tracerr | Barrier is caller `barrier`. Its one write tool is `request_media`, which files a seerr request. It cannot delete, replace or update. | `playbooks/configure-media-dash.yml` allows `192.168.50.225` |

The first permission list is `{"muse":{"media":"read"}}`: media only. Widen it with
`scripts/seed-barrier.sh grant`, then deploy again. Only a person with Vault write access can widen it.

## Media requests

`media: write` adds `request_media`. The agent searches by title, then requests one result by its
`tmdb_id`. A show needs season numbers. Barrier stops an agent after 10 requests in 24 hours, and a
restart clears that count. seerr sends the request to Radarr or Sonarr with its own defaults.
For a show Sonarr already holds, a new season request monitors that season and searches for it.

To take the write away, run `scripts/seed-barrier.sh grant media read` and deploy Barrier. Do that before
you roll `reflex` back, or the older Barrier refuses to start.

Both `grant` commands refuse after the first `keys.yml` sync. From then on, change the `media` level in
`secrets/barrier-grants.yml`, sync, and deploy a Barrier that reads the synced list. "The permission
list", below, has the steps.

Deploy in this order, or tracerr or Barrier refuses to start:

1. `petedio-media-control` `main`, which adds the tool.
2. `petedio-iac` `main`, then `petedio-media-control` `deploy.yml`, which gives caller `barrier` the scope.
3. `reflex` `deploy.yml` with `barrier: true`, which adds the `media: write` level.
4. `scripts/seed-barrier.sh grant media write`, then deploy Barrier again.

## First deploy

The merge applies Terraform and creates LXC 225. Run these in order.

| # | Step | Who |
|---|---|---|
| 1 | `lab-action`: `playbook_check`, then `playbook_apply`, on `access/ssh-ca-barrier-225.yml`. | Thread, Pedro taps `lab-write` |
| 2 | Protected apply of `vault-config`: the `deploy-barrier` policy, JWT role and SSH role. | Thread, Pedro taps |
| 3 | `scripts/seed-barrier.sh seed` | Pedro |
| 4 | `scripts/deploy-media-dash.sh`, so tracerr accepts caller `barrier` from `.225`. | Pedro or a host session |
| 5 | Deploy Barrier: `reflex` `deploy.yml` with the input `barrier: true`, or `scripts/deploy-barrier.sh -e barrier_binary_src=/absolute/path/to/reflex/dist/barrier`. | CI, or Pedro |
| 6 | Join the tailnet: on `barrier-225`, run `tailscale up --hostname=barrier` and open the login URL it prints. | Pedro |
| 7 | Deploy Barrier again. The play runs `tailscale serve`. | CI, or Pedro |

Before step 7, in the Tailscale admin console: check that HTTPS certificates are on (DNS page), and
disable key expiry for `barrier` (Machines page), or it drops off the tailnet later. No auth key is
stored anywhere.

The agent's device can already reach the lab LAN through the subnet router, so Barrier does not limit
what the agent reaches. A tailnet policy that allows the agent only `barrier:443` is separate work
(PET-1285).

## Add health, search, Plane and messages

Each service needs a login before Barrier can grant it (PET-1283, PET-1286). Run these after the first deploy, and after `reflex` `main` passes the optional logins.

| # | Step | Who |
|---|---|---|
| 1 | In `ansible/`: `ansible-playbook playbooks/access/mint-pve-audit-token.yml -e pve_client=barrier`. It mints Barrier's own read-only Proxmox token. | Pedro or a host session |
| 2 | `scripts/search-secrets.sh create barrier`, then `scripts/deploy-search.sh`. | Pedro |
| 3 | `scripts/seed-barrier.sh add-reads`. It copies each login that exists, names each one it skips, and grants each new service. | Pedro |
| 4 | Deploy the journal: `hippocampus` `deploy.yml`, or `scripts/deploy-hippocampus.sh`. | CI or a host session |
| 5 | Deploy Barrier again. The play reads each granted service once and fails if a read fails. | CI, or Pedro |

Plane uses a copy of lab-agent's key, so the two share its limit of 120 calls a minute.

## Prove it

1. The play prints how many tools the `muse` key reaches.
2. From another tailnet device, `GET https://barrier.<tailnet>.ts.net/health` returns `{"status":"ok"}`.
3. With the key, `GET /api/tools` lists the media tools. Without the key, it returns 401.
4. The play reads the download queue through Barrier and fails unless that returns 200.

## Operate

| Task | Command |
|---|---|
| Give the agent its key | `vault kv get -field=muse_token kv/services/barrier \| pbcopy` |
| See the permission list | `scripts/seed-barrier.sh show` |
| Change one permission | Edit `secrets/barrier-grants.yml`, merge, run `keys.yml` `action=sync`, tap, then deploy Barrier. Until the deploy reads the synced list (step 2 below), do not sync: `scripts/seed-barrier.sh grant` is the change that takes effect. See "The permission list" below. |
| Replace the key | `scripts/seed-barrier.sh rotate`, then deploy. Move the `kv/services/barrier` expiry date in `secrets/register.yml` 90 days on. |
| Prove the old key is dead | After the deploy, a call with the old key returns 401. |
| Key age warning | The nightly secrets register run warns 30 days before the recorded date. Barrier itself keeps accepting the key. |
| Read the call log | In Loki: `{unit="barrier.service"}`. Each tool call that runs logs the caller, the tool and `ok`. A 401, 403 or 429 refusal logs its status. It ships after `observability/configure-log-shipping.yml` runs. |
| Cut all access now | `systemctl disable --now barrier` on `barrier-225`. A deploy starts it again. |
| Restart | `systemctl restart barrier` |

After the first deploy, record the host in `vault/Hosts/hosts-inventory.md` and a host note.

## The permission list

`secrets/barrier-grants.yml` is what each agent may do. `keys.yml action=sync` writes it to `kv/services/barrier-grants` after your tap (PET-1282). The deploy does not read that path yet: `reflex` `deploy.yml` and `scripts/deploy-barrier.sh` take `grants` from `kv/services/barrier` only, so a synced list has no effect until step 2 below merges. The plan shows the whole list as a `set-grants` line.

Until the first sync writes that path, Barrier uses the `grants` field in `kv/services/barrier`, which `scripts/seed-barrier.sh grant` sets. After the first sync, `grant` refuses, and the `grants` field that `show` prints is not the live list.

Steps to turn it on, once, in order:

| Step | What | Who |
|---|---|---|
| 1 | Right after the merge, run `vault-config-protected-apply.yml` and approve it. It changes `keys-list`, `keys-sync` and `deploy-barrier`. Until then, the other Vault apply path refuses its plan, and `vault-config-watch.yml` reports the change. | A thread, with Pedro's tap |
| 2 | Merge the `reflex` change that reads the new path. A Barrier deploy before step 1 fails closed on a refused read. | A thread |
| 3 | Run `keys.yml` `action=sync`, approve it, then deploy Barrier. | A thread, with Pedro's tap |

Give a service a level only after its login exists. The deploy fails when a granted service has none.
