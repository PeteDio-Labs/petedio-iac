# lab-action

Source: `.github/workflows/lab-action.yml`

| | |
|---|---|
| **Trigger** | `workflow_dispatch` with inputs `action`, `target`, `args`, `change_id`, `pet` and `request_id`. `change_id` and `pet` are required (`CHG-0029`). |
| **Runner** | Self-hosted runner on the LAN (LXC 232 or 233, label `[self-hosted, linux, x64, homelab]`) |
| **Touches** | `lab_verify` (`scripts/lab-verify.sh --quiet`, creates and deletes temporary storage files), `lab_updates`, `lab_probe` (one read-only probe inside LXC 237: journal, mtrace, media_ask, guests, health, backup_jobs, vzdump_log, node_tasks, schedule), `repo_vars` (names in `scripts/lab-repo-vars.txt`), `playbook_check` and `playbook_apply` on the Proxmox node groups. |
| **Vault** | Role `lab-action-read`, bound to ref, event and this file (`vault-config/auth.tf`). |
| **Secrets** | None in Actions. |
| **Gates** | <br>• `.github/actions/run-stamp` refuses a run with no valid `change_id` and `pet` before the Vault sign-in, and prints a `run-stamp {json}` line before and after it for the run ledger.<br>• Only `playbook_apply` waits on `lab-write` (Pedro approves; `main` only).<br>• A playbook must be listed in `scripts/lab-playbooks.txt` and pass `scripts/lab-playbook-guard.py`, which refuses an unmarked `check_mode: false` task.<br>• The `run` job checks first; the `apply` job runs the same commit.<br>• The log is public: status and counts only, key-shaped strings masked, no `--diff` to Ansible.<br>• No concurrency group on `run`, so a newer dispatch never cancels an older read.<br>• The `apply` job has one group per target, so a run at its tap does not block another target's apply. The one `iac` runner runs one lab-action apply at a time. Targets that can restart a node, guest or shared service stay in the `lab-write` group with the other apply workflows (the list is in `lab-action.yml`). |
| **Run it** | `gh workflow run lab-action.yml --ref main -f action=lab_verify -f change_id=CHG-<n> -f pet=PET-<n>` (`change_id=solo` when `scripts/change.py lookup PET-<n>` in `petedio-pm` prints `none`), then read the run log. For `playbook_apply`, post the run link and Pedro taps approve. An apply of `base/patch-guests.yml` needs `-f args=batch=apps`, `batch=platform` or `batch=plex` (the batches in `scripts/lab-window-batches.txt`, with the backup gate), because every guest at once does not fit the job's 28 minutes; a check may run on all guests. |

A check cannot see `command` and `shell` tasks, because Ansible skips them in check mode. Read the check's skipped count, not only its changed count, before you approve an apply.

## Guest playbooks (PET-898)

A playbook reaches guests when `scripts/lab-guest-playbooks.txt` names it with the inventory groups it may reach. It must also be in `scripts/lab-playbooks.txt`, so the guard, the free check and the `lab-write` tap for apply all apply.

No guest SSH key or certificate is involved. `scripts/lab-playbook.sh` reads the live guest list from a node over the pinned host keys. `scripts/lab-guest-inventory.py` then gives each guest in those groups the `community.proxmox.proxmox_pct_remote` connection: SSH to the guest's node as root with the `lab-runner` certificate, then `pct exec <vmid>`. The plugin uses paramiko, so the image pins `paramiko`, `bcrypt`, `pynacl` and `invoke`, and the pinned host-key file is also mounted at `/etc/ssh/ssh_known_hosts`.

The run stops, with the host named, when a guest has no `-<vmid>` suffix, is not in the cluster list, is stopped or is a QEMU VM. A guest play that needs a Vault token or an AppRole file cannot run here, because the runner holds neither.

To prove the path, dispatch `action=playbook_check`, `target=base/guest-reach.yml`. Read the recap: every guest in the groups must appear, with `failed=0` and `unreachable=0`.
