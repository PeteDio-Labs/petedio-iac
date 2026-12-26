# The lab-write runner (runner-write-250)

`runner-write-250` (LXC 250, `192.168.50.250`, pve03) runs tapped apply jobs only, one at a time. The first was the `apply` job of
`vault-config-apply.yml`. It exists so that a token Pedro approved never shares a box with code
nobody approved (PET-993).

## Why the shared runners are not enough

Runners 232 and 233 are long-lived services. Every repository in the org can target 233, and `petedio-iac` alone targets 232 (`PET-889`). A job
runs as the `runner` user, which holds Docker, and it leaves files and processes behind. Some of
those jobs run code that no one reviewed: a push to `main` in a repository with no review rule,
or a branch's own copy of a workflow file. Code from such a job can wait on the box for the next
job and take what that job holds. The Vault role binding stops a wrong job from minting a token.
It does not stop a wrong job from waiting for the right one.

## What makes this box different

| Control | How | What it stops |
|---|---|---|
| Scope | Registered with the `petedio-iac` repository, not the org | A job from any other repository |
| Gate | A root-owned job-started hook, `/usr/local/sbin/lab-write-job-gate.sh` | A job that is not a listed workflow file on `main`, started by `workflow_dispatch`. This covers a branch's copy of a workflow that asks for the `lab-write` label. |
| No root | No Docker, no sudo, and the hook is set in a root-owned systemd drop-in | The runner user editing or unsetting the gate |
| Label | `lab-write`, which only the apply job asks for | A job landing here by accident |

The list holds four files: `vault-config-apply.yml`, `vault-config-protected-apply.yml`
([vault-protected-apply.md](vault-protected-apply.md)), and, since `PET-998`, `aws-apply.yml` and
`deploy-offsite-watchdog.yml`. The box runs one job at a time, so a long AWS apply delays a gated
Vault apply.

The list of workflow files is `runner_gate_workflows` in
`ansible/playbooks/services/configure-runner-write.yml`. Each line you add puts another job on
the box that holds the apply token, so treat a change to that list as a trust-boundary change.

## Limits

- The gate reads the variables the runner sets from the job message (`GITHUB_REPOSITORY`,
  `GITHUB_REF`, `GITHUB_EVENT_NAME`, `GITHUB_WORKFLOW_REF`). GitHub documents that a workflow
  cannot overwrite a `GITHUB_*` default variable. The canary below is the live proof for this box.
- The box is long-lived, not rebuilt per job. The gate keeps unreviewed code off it, so there is
  nothing for a later job to inherit. An ephemeral runner would need an org credential on the
  box to register again after each job, which is a larger risk than it removes.
- `keys.yml`, `rotate-secret.yml`, `lab-action.yml` (tapped actions) and `deploy-uptime-kuma.yml`
  still run their approved jobs on the shared runners. The first two need Docker. The other two
  need Ansible and an SSH certificate pinned to the addresses of 232 and 233. Moving each one is a
  separate change.
- While this box is down, a gated apply waits in the queue. Apply from the Mac with
  `scripts/apply-vault-config.sh` instead.

## Build or rebuild it

1. Merge the change that declares `module.runner_write`. The `terraform` workflow creates the
   container on merge.
2. On the Mac, from `ansible/`, mint a repository registration token and run the play. The token
   lives about one hour.

   ```bash
   umask 077
   gh api -X POST repos/PeteDio-Labs/petedio-iac/actions/runners/registration-token \
     --jq '{github_runner_reg_token: .token}' > /tmp/runner-write-secret.json
   ansible-playbook playbooks/services/configure-runner-write.yml -e @/tmp/runner-write-secret.json
   rm -P /tmp/runner-write-secret.json
   ```

   The play ends by running the gate against a refused job and an allowed one. Its last task
   prints both results.
3. Dispatch the canary from `main` and from a branch. **Both runs must end red**, with
   `lab-write gate: REFUSED` in the log. A log that says `FAULT. bash read a job's BASH_ENV`
   is a failed canary even though the run is red: a job's environment reached the gate.

   ```bash
   gh workflow run lab-write-runner-canary.yml --ref main
   gh workflow run lab-write-runner-canary.yml --ref <any branch>
   ```

4. Dispatch `vault-config-apply.yml` on `main`. With an empty plan the apply job is skipped, so
   the first approved apply is the proof that a listed job passes the gate. Its log shows
   `lab-write gate: ok`.

## When the canary is green

A green canary means an unlisted job ran on this box. Do not approve a gated apply. Run the play
again, read its proof tasks, and run the canary again. If a job you cannot account for ran here,
rebuild the container: destroy and recreate it through Terraform, then start at step 2.

## Terraform on the runners

`ansible/roles/runner-terraform` installs the pinned terraform in `/opt/runner-tools` on
runner-232, runner-233 and runner-write-250. `.github/actions/setup-terraform` uses that binary.
A runner without it downloads the release in the job and logs a warning.

To install or update it, run this from the Mac, in `ansible/`:

```bash
ansible-playbook playbooks/services/configure-runner-terraform.yml
```

To change the version, change `runner_terraform_version` and `runner_terraform_sha256` in the
role, and `terraform_version` in the workflows.
