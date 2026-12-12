# lab-window

Source: `.github/workflows/lab-window.yml`

| | |
|---|---|
| **Trigger** | `schedule` only: Saturday 04:30 and 05:00 ET, Monday 04:30 ET, and a watch on Tuesday 17:00 UTC. Each slot lists both UTC hours that can mean that ET time. |
| **Runner** | Self-hosted LAN runner. |
| **Touches** | `base/patch-guests.yml` on the batch's guests, through `scripts/lab-action.sh playbook_window`. No reboot, no autoremove, held packages stay held. |
| **Vault** | Role `lab-window`, bound to this file, `main` and the `schedule` event (`vault-config/ssh.tf`). It signs the lab-runner certificate and reads one notify token. |
| **Gates** | No tap. Three limits replace it: the Vault binding, a batch list in `scripts/lab-window-batches.txt`, and a backup gate that refuses a node whose newest finished backup is older than 30 hours. |
| **Alerts** | One Discord message on failure, through `scripts/lab-window-notify.sh`. Success writes the run summary only. The Tuesday watch sends one message when a batch has no finished run in 8 days. |

## The windows

| Batch | When (ET) | Guests | Kuma window |
|---|---|---|---|
| `apps` | Saturday 04:30 | media apps, tooling, staging | `patch-window-apps`, 04:25 for 40 minutes |
| `platform` | Saturday 05:00 | Postgres, MinIO, Plane, Authentik, Vault last | `patch-window-platform`, 04:55 for 50 minutes |
| `plex` | Monday 04:30 | plex-gpu, plex-remote | `patch-window-plex`, 04:25 for 40 minutes |

The nightly backup ends by 03:15, and Plex's weekly backup holds Sunday 04:00, so no patch window touches either.

## What stops a batch

| Fault | Result |
|---|---|
| Backup older than 30 hours, or no finished backup | The node refuses to patch. One message. |
| A running guest on no line of `scripts/lab-window-batches.txt` | The play fails before any patch. Add the guest to the file. |
| A batch guest not running, or one apt failure | `lab-window.py verify` fails and names the guest. One message. |
| A host unreachable | The playbook summary fails the run. One message. |
| A window that never starts | The Tuesday watch sends one message. |

A guest still down when its Kuma window ends alerts as usual.

## Test it

`python3 scripts/test-lab-window.py` drives the clock, the gate, the verify step, the alert against a fake endpoint, the watch, and the real Kuma provisioner against a fake Kuma. CI runs it in `keys-check`.

## Villains

Reverse-Flash and Clock King test the windows, alone or as a duo under one strike ID (`scripts/villain/guard.py check duo`). They hit decoys only, hold, then undo. The live strike waits for the decoys in `scripts/villain/targets.txt`. The schedule is not a decoy, so the missed-window watch is proven by the offline test.

## Apply path

Adding the `lab-window` role is a Vault change that the CI guard refuses by design. `scripts/apply-vault-config.sh` applies it from the Mac, once.
