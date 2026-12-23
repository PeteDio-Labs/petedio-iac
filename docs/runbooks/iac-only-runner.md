# Give petedio-iac its own runner (runner-232)

`runner-232` registers with the `petedio-iac` repository instead of the org, and `petedio-iac`'s
jobs ask for its `iac` label. A job from a repository with an unprotected `main` then cannot share
a box with an `iac` apply (`PET-889`).

## What changes

| | Before | After |
|---|---|---|
| `runner-232` | Any repository in the org | `petedio-iac` only |
| `runner-233` | Any repository in the org | Any repository in the org |
| `petedio-iac` jobs on `homelab` | 232 or 233 | 232 only |

## Limits

- `petedio-iac` runs one shared-runner job at a time, so a long apply delays the next job.
- Until the backup below exists, `petedio-iac` jobs wait while 232 is down.
- `runner-233` still runs `media-iac` and `reflex` jobs beside unprotected repositories.
- The SSH certificate roles still accept both runner addresses. Narrowing them is a later change.

## Host step (Mac)

Run these steps **before** you merge the change that moves the workflows. Until the merge, `iac`
jobs still match both runners.

1. Check that `runner-232` is idle: `gh api orgs/PeteDio-Labs/actions/runners`.
2. Mint a removal token and remove the org registration:

   ```bash
   gh api -X POST orgs/PeteDio-Labs/actions/runners/remove-token --jq .token |
     ssh -i ~/.ssh/id_ed25519_ansible root@192.168.50.232 'set -e; read -r T
       cd /home/runner/actions-runner
       ./svc.sh stop; ./svc.sh uninstall
       su runner -s /bin/bash -c "./config.sh remove --token $T"'
   ```

3. From the change's branch, in `ansible/`, register it with the repository:

   ```bash
   umask 077
   gh api -X POST repos/PeteDio-Labs/petedio-iac/actions/runners/registration-token \
     --jq '{github_runner_reg_token: .token}' > /tmp/runner-232-secret.json
   ansible-playbook playbooks/services/configure-runner.yml --limit runner-232 -e @/tmp/runner-232-secret.json
   rm -P /tmp/runner-232-secret.json
   ```

4. Check the result: `gh api repos/PeteDio-Labs/petedio-iac/actions/runners` lists `runner-232`
   online with the labels `homelab`, `plane` and `iac`.

Stop if the removal fails, or if the runner is not online after step 3. To recover, run the play
from `main`, which registers it with the org again.

## Undo

1. Revert the change on `main`, so `iac` jobs ask for `homelab` again.
2. Repeat step 2 with `repos/PeteDio-Labs/petedio-iac/actions/runners/remove-token`.
3. Run the play from `main` with an org registration token.

## Add the backup runner (runner-220)

`runner-220` (LXC 220, `192.168.50.220`, pve02) is a second `petedio-iac`-only runner, so `iac`
jobs keep running when 232 or pve03 is down. The other repositories still have one runner, 233.

Do these after the first host step, in this order:

1. Check that nothing answers on `192.168.50.220`: `ping -c2 192.168.50.220` fails.
2. Merge the change. The `terraform` workflow creates the container.
3. Apply `environments/homelab/vault-config`, so the SSH certificate roles accept `.220`. If the
   gated workflow refuses the lab roles, run `scripts/apply-vault-config.sh` from the Mac.
4. Set the container features: run `playbooks/proxmox/configure-lxc-features.yml` for 220, as
   for any new guest.
5. Register it, from `ansible/`, with a repository registration token as in step 3 above:
   `ansible-playbook playbooks/services/configure-runner.yml --limit runner-220 -e @<file>`.

Register only after step 3. A job that needs a certificate fails on a runner the roles refuse.

To undo it, remove the runner from the repository, then revert the change.
