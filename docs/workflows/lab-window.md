# lab-window

Source: `.github/workflows/lab-window.yml`

| | |
|---|---|
| **Trigger** | A dispatch from Reflex (pete-bot on 237) at each slot, and a `schedule` backup: Saturday 04:30 and 05:00 ET, Monday 04:30 ET, and a watch on Tuesday 17:00 UTC. GitHub started the Monday 2026-12-14 schedule run 21 hours late, which is why the dispatch exists. Reflex holds the dispatch token as `windows_token` in `kv/services/pete-bot` (`scripts/seed-pete-bot-windows-token.sh`, fine-grained, petedio-iac only, Actions read and write); without it the dispatcher is off and the log says so. A dispatch names a slot (`apps`, `platform` or `plex`) as a hint: `plan --slot` checks it against the clock, so a dispatch outside its slot plans `none` and patches nothing. Each schedule slot has two entries, one per UTC hour that can mean that ET time. An entry names one hour, so the run in the wrong DST hour plans `none`. |
| **Runner** | Self-hosted LAN runner. |
| **Touches** | `base/patch-guests.yml` on the batch's guests, through `scripts/lab-action.sh playbook_window`. No reboot, no autoremove, held packages stay held. |
| **Vault** | Role `lab-window`, bound to this file, `main` and the `schedule` event, and `lab-window-dispatch`, the same binding for the `workflow_dispatch` event (`vault-config/ssh.tf`). A second role, because an update may not widen a role's event. It signs the lab-runner certificate and reads one notify token. The Tuesday watch uses `lab-window-watch`, which reads the notify token and signs nothing. |
| **Gates** | No tap. Three limits replace it: the Vault binding, a batch list in `scripts/lab-window-batches.txt`, and a backup gate that refuses a guest with no backup archive of its own newer than 30 hours. It reads the archives on the node's backup storages, because a nightly `--all` job leaves no per-guest task. Vault (223) is exempt because `vault/vault-snapshot.yml` snapshots it, and staging (249) because git rebuilds it. Ollama (246) is on `skip`: pve01 has no backup job. The classifier grades every file the window runs tier 2, so a person reads a change before it merges. |
| **Alerts** | One Discord message on failure, through `scripts/lab-window-notify.sh` to the hub's `/v1/post` at severity `page`. The key is the batch and the status, so the hub holds a repeat for six hours and gives each message an `AL-` reference. The run link sits in angle brackets so Discord shows no preview card. Success writes the run summary only. The Tuesday watch sends one message when a batch has no finished run in 8 days. |

## The windows

| Batch | When (ET) | Guests | Kuma window |
|---|---|---|---|
| `apps` | Saturday 04:30 | media apps, tooling, staging, n8n, CI workers | `patch-window-apps`, 04:25 for 60 minutes |
| `platform` | Saturday 05:00 | Postgres, MinIO, Plane, Authentik, Barrier, the IDE, Ollama 252, Hippocampus, the warehouse, Vault last | `patch-window-platform`, 04:55 for 90 minutes |
| `plex` | Monday 04:30 | plex-gpu, plex-remote | `patch-window-plex`, 04:25 for 60 minutes |

The nightly backup ends by 03:15, and Plex's weekly backup holds Sunday 04:00, so no patch window touches either.

## What stops a batch

| Fault | Result |
|---|---|
| A chosen guest has no archive under 30 hours | The node refuses to patch. One message. |
| A dispatched run starts more than 20 minutes after its slot | It patches nothing, fails red and sends one message: its Kuma mute would be closing. |
| A schedule run starts more than 20 minutes after its slot | It patches nothing and says nothing. GitHub starts schedule runs hours late as a rule, and Reflex's dispatch is the on-time start. Reflex's miss message covers a dispatch that failed while Reflex ran with a token. If Reflex is down or has no token, or GitHub accepts a dispatch that then waits more than 180 minutes for a runner, the first alert is the Tuesday watch. |
| The patch step passes 28 minutes | It stops, because the runner certificate lasts 30 minutes. One message. |
| A running guest on no line of `scripts/lab-window-batches.txt` | The play fails before any patch. Add the guest to the file. |
| A chosen guest does not report, or one apt failure | `lab-window.py verify` fails and names the guest. One message. |
| A batch guest is not running | The result lists it under "not running". Kuma alerts for it when the window ends. |
| A host unreachable | The playbook summary fails the run. One message. |
| A window that never starts, or starts and patches nothing | The Tuesday watch sends one message. It counts only runs whose patch step ran. |

A guest still down when its Kuma window ends alerts as usual.

## Test it

`python3 scripts/test-lab-window.py` drives the clock, the gate, the verify step, the alert against a fake endpoint, the watch, and the real Kuma provisioner against a fake Kuma. CI runs it in `keys-check`.

## Villains

Reverse-Flash and Clock King test the windows, alone or as a duo under one strike ID (`scripts/villain/guard.py check duo`). They hit decoys only, hold, then undo. The guard picks from the decoys in `scripts/villain/targets.txt`, and run through `ansible/playbooks/villain/reverse-flash.yml`, `clock-king.yml` and `duo.yml`. Their faults are `broken-apt`, `leave-down`, `slow-apt` and `hold-lock`; `leave-down` stops the decoy like the Joker's `stop`. The schedule is not a decoy, so the missed-window watch is proven by the offline test.

## Apply path

The batch comes from the schedule entry, never from the clock at run time, so a delayed or queued run still patches its own batch. 237 is never patched by a window, because it carries the failure message.

Adding the `lab-window` and `lab-window-watch` roles is a Vault change. The regular gated apply refuses both names as privileged. The protected apply (`vault-config-protected-apply.yml`, Pedro's tap on `vault-admin`) takes them: `scripts/vault-config-guard.py` holds a `PROTECTED_GRANTS` row and an `ATTACH_GRANTS` row for the `lab-window` policy, each for the one path `ssh-client-signer/sign/lab-runner` with `update`. No other policy can sign for `lab-runner` through that path, and only the JWT role `lab-window` with its exact claims (this repository, `main`, event `schedule`, `lab-window.yml`) can gain the policy. An AppRole, a token role or a JWT role with other claims is refused. Until the apply runs, the scheduled run cannot mint and the watch cannot send.
