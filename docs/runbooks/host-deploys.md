# Host deploys from GitHub Actions

Eight host configurations deploy from a `deploy-<name>.yml` workflow instead of a script that an
operator runs. Each workflow logs in to Vault through GitHub OIDC, reads only that deploy's
records, signs a 30-minute SSH certificate for one principal, and connects to one host with it.
None of these deploys reads the shared `kv/iac/lxc-ssh` key. `ansible-claude-247.yml` still does. The pattern is the `petedio-search` deploy
(`search-cd`, `search-deploy`, PET-526, PET-771).

| Workflow | Playbook | Host | Vault role (OIDC) | SSH principal |
|---|---|---|---|---|
| `deploy-plane.yml` | `services/configure-plane.yml` | `plane-235` | `deploy-plane` | `deploy-plane` |
| `deploy-minio-data.yml` | `services/configure-minio-data.yml` | `minio-data-245` | `deploy-minio-data` | `deploy-minio-data` |
| `deploy-metrics.yml` | `observability/configure-metrics.yml` | `metrics-240` | `deploy-metrics` | `deploy-metrics` |
| `deploy-lab-watchdog.yml` | `observability/configure-lab-watchdog.yml` | `claude-247` | `deploy-lab-watchdog` | `deploy-lab-watchdog` |
| `deploy-codex-248.yml` | `services/configure-codex.yml` | `codex-248` | `deploy-codex-248` | `deploy-codex-248` |
| `deploy-backup-store.yml` | `backup/configure-backup-store.yml` | `pve01`, `pve02`, `pve03` | `deploy-backup-store` | `deploy-backup-store` |
| `deploy-staging-249.yml` | `services/configure-staging.yml` | `staging-249` | `deploy-staging-249` | `deploy-staging-249` |
| `deploy-uptime-kuma.yml` | `services/configure-pete-pi.yml` | `pete-pi` | `deploy-uptime-kuma` | `deploy-uptime-kuma`, as `pedro` |

`ansible-claude-247.yml` already deploys `claude-247`'s identities. It still reads the shared
key. Moving it to a `deploy-claude-247` principal is a separate change.

## Run a deploy

To deploy, dispatch the workflow on `main`:

```
gh workflow run deploy-plane.yml --ref main
```

A thread dispatches it with the GitHub tools it already has. The job fails unless Ansible
reports every expected host with `failed=0` and `unreachable=0`. The last log line names the
hosts the play matched, the hosts the recap reported, and the changed, failed and unreachable
counts.

A dispatch from any ref but `main` fails in its first step. A dispatch needs no approval. It deploys code that is already on `main`, which a review
approved, the same as the `petedio-search` and `petedio-media-control` deploys on merge.

## One-time setup

Do these in order, once.

1. **Apply `vault-config`.** On the Mac, from the repository root:
   ```
   export VAULT_ADDR=https://192.168.50.223:8200
   export VAULT_CACERT="$PWD/environments/homelab/vault-ca.crt"
   ./scripts/apply-vault-config.sh --plan-only
   ./scripts/apply-vault-config.sh
   ./scripts/vault-verify.sh
   ```
   The plan adds one `vault_ssh_secret_backend_role.host_deploy`, one `vault_policy.host_deploy` and
   one `vault_jwt_auth_backend_role.host_deploy` for each deploy not yet applied, and destroys nothing.
2. **Trust the CA on the guests the play lists, and list the new principal on the nodes.** Dispatch `lab-action.yml` with `action=playbook_apply`
   and `target=access/configure-ssh-ca-deploy-hosts.yml`. The check runs first with no approval. Approve
   the `lab-write` environment on the run page in a browser: the GitHub iOS app doesn't show the
   button. One tap covers those guests and the three nodes' principals files.
3. **Dispatch any deploy.** The first run is the first certificate login to that host.

`backup-store` signs its own `deploy-backup-store` principal, not `lab-runner`, so a dispatch never gets the principal that `lab-action.yml` gates behind the `lab-write` tap. Step 2 lists it on the nodes.

## Deploy Uptime Kuma to pete-pi

`deploy-uptime-kuma.yml` waits for approval, as `deploy-offsite-watchdog.yml` does. Its job uses the `lab-write` environment, so you approve each run in a browser on the run page. Pete-pi is the fault-study instrument so a person decides when it converges.

The Pi is a Raspberry Pi with no node to `pct exec` through. The certificate's principal is `deploy-uptime-kuma`, and the Pi lists it in `/etc/ssh/auth_principals/pedro`, so the job logs in as `pedro` with no stored key. To set that up once, run `scripts/trust-ssh-ca-pete-pi.sh` from the Mac or claude-247. It writes three files on the Pi, never edits `authorized_keys`, and prints the `sshd -T` read-back.

The job reads `kv/services/uptime-kuma` and `kv/services/pete-bot`, and fails when either is absent. `deploy-uptime-kuma.sh` allowed a missing bearer token and provisioned monitors that alert nobody (PET-374), so the workflow does not. `kv/services/backup-health` stays optional. The first seed of `kv/services/uptime-kuma` still needs the Keychain root token, so run `deploy-uptime-kuma.sh` once on a fresh Vault.

The host key check is off, as for the five guest deploys, because the runner pins no key for the Pi. The runner's `lab-updates` still skips pi1, because that script does not sign this certificate.

## What a deploy writes

The play configures the host as before. Secrets travel in an extra-vars file in a `0700`
directory, never as arguments, and every value is masked in the log before anything runs. The
certificate and key live in the same directory and are deleted when the job ends, even on
failure. The Vault token is revoked as soon as the certificate is signed.

## Limits

- The `lab-write` gate covers the trust play only. Of the deploy workflows, `deploy-uptime-kuma.yml` and `deploy-offsite-watchdog.yml` have an approval step.
- The guest deploys set `StrictHostKeyChecking=no`, as `ansible-claude-247.yml` does. The
  node deploy (`backup-store`) checks the runner's pinned node host keys.
- A sealed Vault fails the login in the first minute.
- A change to a Vault policy in `deploy-hosts.tf` needs a `vault-config` apply before the
  workflow sees it.

## Still by hand

| Script | Why it stays |
|---|---|
| `deploy-vault-seal.sh` | The AWS key that opens Vault's KMS seal lives in the Mac Keychain. A runner or Vault cannot hold the key that opens Vault. |
| `deploy-uptime-kuma.sh` | The first seed of `kv/services/uptime-kuma` needs the Keychain root token, and the Keychain mirror of the password is the break-glass copy. A repeat deploy runs from `deploy-uptime-kuma.yml`. |

## Related

- `docs/runbooks/ssh-ca.md` for the CA and its signing roles.
- `environments/homelab/vault-config/deploy-hosts.tf` for the roles and policies.
- `scripts/ci-deploy.py` for what each deploy stages.

## pete-bot deploy (media-dash-237)

The pete-bot repo's `deploy.yml` runs on every push to its `main`, not from a dispatch here. It
signs a 30-minute SSH certificate for the `deploy-pete-bot` principal and connects to `media-dash-237`
with it. It no longer reads `deploy_ssh_private_key` from `kv/services/pete-bot`.

To set it up, do these in order before you merge the pete-bot change:

1. Apply `vault-config`, which adds the `deploy-pete-bot` signing role and lets `pete-bot-cd` sign it. The name follows the `deploy-<name>` pattern that `scripts/vault-config-guard.py` allows, so the gated `vault-config-apply.yml` can take it. If the guard refuses the plan, run `scripts/apply-vault-config.sh` on the Mac.
2. Dispatch `lab-action.yml` with `action=playbook_apply` and `target=access/configure-ssh-ca-deploy-hosts.yml`.
   The play now also trusts the CA on 237 and lists `deploy-pete-bot` in root's principals file.
3. Merge the pete-bot change. The next push to its `main` is the first certificate login to 237.

A merge before steps 1 and 2 fails the deploy at the signing step, not silently. `configure-pete-bot.yml`
revokes every `pete-bot-cd` key on 237, so reverting the pete-bot change does not restore the old login.
To roll back, restore the key by hand on 237 or fix the certificate path. Pedro deletes the old key
fields from Vault after the revoke has run.

## Staging power (CT 249)

`staging-power.yml` runs CT 249 only while a staging site has pending work and time on its own clock. It runs every 5 minutes on the LAN runner.

**Staging standard (every staging site):** each site has its own 24-hour clock. A push newer than the site's marker starts that clock, and the site shows its build only while the clock runs and its work is unmerged. When the clock ends, the site returns to its placeholder page and stays there until a newer push. A merge into `main` returns it to the placeholder at once. The box stops when no site is served. The dashboard alerts at 3, 9 and 20 hours of box uptime. CT 249 is excluded from the nightly pve03 backup job, because that job restarted the box and reset its uptime.

**To add a staging site,** add one entry to `ansible/playbooks/files/staging-sites.json` (`name`, `base`, and a `branch` or `release` source). Both `staging-power.py` and the container's site list read that file. The hostname route in `cloudflare-routes.tf`, the site's Caddy block and its deploy workflow are still separate changes. After you merge, apply `services/configure-staging.yml`.

**Roll out in this order,** because the runner's script needs the node's new words: apply `services/configure-staging-power.yml`, then `services/configure-staging.yml`, then merge the `backup-store` change.

- To force a state, dispatch `staging-power.yml` with `mode` set to `start`, `stop` or `status`.
- The runner never calls Proxmox directly. It signs a `staging-power` SSH certificate that runs one forced command on pve03, `/usr/local/sbin/staging-power`. That command accepts only `status`, `clock`, `start`, `stop`, `teardown`, `sites`, and `site-on`, `site-off` and `site-reset` with one site name, plus `start-manual` and `reap`, and only for the guest named `staging-249`. `sites` prints each site's clock marker and whether it shows a build.
- The `auto` mode reads `kv/services/staging-app`. If the secret is not seeded, the run fails and stops nothing.
- Each run prints what it examined: files compared, commits read and the decision.
- To install the node script, apply `access/configure-ssh-ca-deploy-hosts.yml` and then `services/configure-staging-power.yml` through `lab-action.yml`.
