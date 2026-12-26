# Read and fix lab machines from a thread (`PET-1356`)

Dispatch `lab-action.yml` on `main` with `change_id` and `pet`. The run log is public, so each probe
prints numbers, states and unit names, and no journal line.

## Reads, with no tap

| `action=lab_probe`, `target=` | `args` | What you read |
|---|---|---|
| `capacity` | none | Disk and memory percent for each node, storage and running container |
| `backups` | none | Each guest's newest backup: age, size and storage |
| `gpu` | none | Each node's GPUs: use, memory and temperature |
| `failed_units` | none | Failed systemd units on each node and running container |
| `unit_state` | `vmid=246` | One guest's listed units: state, restarts and error-line count for 24 hours |

`UNITS` in `scripts/lab-node-reads.py` lists the guests `unit_state` reads.

## Fixes, behind the `lab-write` tap

| `target=` | What it does | What it never does |
|---|---|---|
| `base/restart-down-units.yml` | Restarts a listed unit that is enabled and down | Restarts a running or disabled unit, or a data service |
| `base/clean-guest-disks.yml` | On a container at 80% or fuller, runs `apt-get clean` and `journalctl --vacuum-size=200M` | Touches 250 or the decoys 210 to 218 |

Run `playbook_check` first. It names what `playbook_apply` changes.

## What these widen

No Vault policy, SSH principal, group or credential changes. The probes and both playbooks use the
`lab-runner` certificate, which is root on the nodes. Moving the probes to the `lab-read` principal
is follow-up work, after `CHG-0030` lands.
