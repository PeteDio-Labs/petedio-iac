# Bulk CI workers (PET-692)

You change one number, from 0 to 4: the default of `ci_worker_count` in
`environments/homelab/ci-workers.tf`.
Each worker is an LXC on pve03 (VMIDs 226 to 229, 2 cores, 2 GiB, 20 GiB).

## Labels

| Label | Runners | Takes |
|---|---|---|
| `homelab` | 232, 233 | Deploys. The Vault SSH roles for them accept these two addresses only. |
| `iac` | 232 | `petedio-iac` applies and lab actions (`PET-889`). |
| `lab-write` | 250 | Tapped applies ([lab-write-runner.md](lab-write-runner.md)). |
| `ci` | workers | Private checks, through the `CI_RUNNER` variable. |
| `plane` | 232, 233, workers, Pete-Pi | Plane jobs. |

Never give a worker `homelab`: a deploy that lands there fails with `Permission denied`.
Never give 232 or 233 `ci`: private PR code would run on the hosts that sign deploy certificates.
With zero workers, private checks queue until you scale up.

## Before the first scale-up

1. Check that `192.168.50.226` to `.229` answer nothing and sit outside the DHCP pool.
2. Check free memory and `local` disk on pve03. Each worker takes up to 2 GiB and 20 GiB.

## Scale up

1. Merge a PR that raises `ci_worker_count`. The apply creates the containers. No tap is needed.
2. From a machine with `gh` (`admin:org`) and the lab keys, run `bun scripts/runner-fleet.ts up`.
   The command sets `nesting` and `keyctl`, restarts each new worker, installs Docker and the
   runner, registers it, and fails unless every worker is online.

## Scale down

1. Run `bun scripts/runner-fleet.ts down --keep <new count>`. It refuses a busy runner.
2. Merge a PR that lowers `ci_worker_count`. The apply waits for one `lab-write` approval, then destroys.

## Limits

- Workers do not register at boot. That needs an organization runner credential in the lab,
  and none is stored (`kv/iac/github-runner-pat` is empty).
- Workers are long-lived, like 232 and 233. A job leaves files behind for the next job.
- They do nothing for GitHub-hosted `ubuntu-latest` or `macos-latest` queues.
- A concurrency group still runs one job at a time (`lab-write`, `tf-homelab-apply`, the desk drain).
