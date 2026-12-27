# pve03 GPU lane (ollama-252)

This runbook puts pve03's RTX 3050 Mobile in the GPU pool as the last-resort lane (PET-1067).
Thalamus (the `llm-gateway`) uses this card as the last lane, after the laptop and the two cards on
CT 246. The change needs one reboot of pve03, which holds most of the lab's guests. A tap gates the
reboot.

> **Status: done (`PET-1067`).** On 2026-12-25 `ollama-252` runs and Thalamus reports its `3050` lane
> up. Keep these steps for a rebuild of the host or the card.

## What changes

| Piece | Where | Who runs it |
|---|---|---|
| CT 252 `ollama-252`, and `staging-249` set to stay off at boot | `environments/homelab/ollama-pve03.tf`, `staging.tf` | apply on merge |
| Nouveau blacklist and initramfs, then the pinned driver with DKMS | `playbooks/proxmox/configure-pve03-gpu.yml` | `lab-action.yml` `playbook_apply`, two runs |
| The reboot | a Host step (Mac) | you, by a tap |
| Card passed into CT 252 | `roles/lxc-gpu` | the same play |
| `nesting` on CT 252 | `roles/lxc-features`, entry `"252"` | `playbooks/proxmox/configure-lxc-features.yml`, as a Host step. It is not in the lab allowlist. |
| Ollama, the allowlist and the model inside CT 252 | `playbooks/ollama/configure-ollama-252.yml` | the Mac, because the runner cannot reach guests |

## Before the reboot

1. Merge this change, so apply-on-merge creates CT 252 and sets `onboot` off on `staging-249`.
2. Run `playbook_check` for `proxmox/configure-pve03-gpu.yml`. It asserts that the cluster has three quorate nodes
   and that `staging-249` does not start on boot. It refuses to go on if either fails.
3. Run `playbook_apply` for the same play, after your tap on `lab-write`. On the first run nouveau still holds the
   card, so the play blacklists nouveau, rebuilds the initramfs and ends the host. The run is green. Read its log for
   the line "is prepared", which is the only sign that it stopped early and that no driver is installed. The play
   installs build tools and changes no running guest.
4. Run `lab_verify` and keep its summary line. It is the baseline for the read-back.

## The reboot

Pick a window with no backup, no media session and no deploy. A reboot of pve03 stops the runners,
so run it from the Mac, not from a job on pve03.

1. Check that no `vzdump` task runs and that `pvecm status` shows three quorate nodes.
2. Reboot pve03. Two nodes keep quorum while it is down. The Mac read no HA resources on 2026-12-18; check `ha-manager status` again.
3. Wait for the node. Every guest with `onboot=1` starts. `staging-249` stays off.

Vault opens itself through AWS KMS since 2026-11-18 (PET-946), so nobody unseals it by hand. KMS needs the internet
and the lab's public address. Read the Kuma `vault` monitor after the node returns. If Vault stays sealed,
`docs/runbooks/vault-kms-seal.md` has the recovery.

## After the reboot

1. Run `lab_verify` and compare it with the baseline. Check that `lsmod | grep nouveau` prints nothing on pve03. Look at quorum, `vault-223`, `postgres-rds-231`,
   `plane-235` and the runners.
2. Run `configure-lxc-features.yml` as a Host step with `-e lxc_features_allow_restart_pending=true`. Terraform started CT 252 without `nesting`, so the play writes it and cannot apply it to the running container. Without that variable the play fails its last assertion. The next step restarts CT 252, which applies it. Then run `playbook_apply` for `configure-pve03-gpu.yml` again, after your tap. Nouveau is gone, so the play installs
   driver 580.178.04 with DKMS, creates the device nodes, asserts that `nvidia-smi -L` shows one RTX 3050, and passes
   the card into CT 252. CT 252 restarts once to take the devices, which also applies `nesting`. Run `configure-lxc-features.yml` once more, without the variable, as the read-back: it must report CT 252 running with its features.
3. Copy the card's UUID from `nvidia-smi -L` into `ansible/inventory/host_vars/ollama-252.yml`, as
   `ollama_coder_gpu`, in a small PR. Until then the Ollama play refuses to run.
4. From the Mac, run `ansible-playbook playbooks/ollama/configure-ollama-252.yml`. It pulls the model, so the
   Mac needs the internet. It prints what it examined.
5. Check `curl http://192.168.50.252:11434/api/ps` from the lab. A second check from outside `192.168.50.0/24`
   must get no answer.

## Roll back

- **Before the reboot:** delete `/etc/modprobe.d/blacklist-nouveau.conf` on pve03 and run `update-initramfs -u -k all`.
- **After it:** no guest depends on the NVIDIA module. Remove the devices from CT 252 with
  `pct set 252 --delete dev0,dev1,dev2,dev3`, and stop the container. Terraform keeps the empty CT. To remove the driver,
  run `dkms remove nvidia/580.178.04 --all`, delete `/etc/modules-load.d/nvidia.conf` and the nouveau blacklist, run
  `update-initramfs -u -k all`, and reboot in a window.

## Idle-card memory warnings

An idle card logs `NVRM: ... Out of memory [NV_ERR_NO_MEMORY]` on pve03 each time CT 252's metrics timer runs
`nvidia-smi`, about every 30 seconds. The lines stop while a model is loaded, and the lane works.

Read on pve03 on 2026-12-27 with the card idle (`PET-1387`): PCI runtime power `control=auto` with about 154
hours suspended, driver runtime D3 fine-grained, legacy persistence mode already on, 64 lines in 30 minutes. So
persistence mode does not stop the lines. The likely cause is the card waking from runtime suspend.

`proxmox/configure-pve03-gpu-power.yml` sets `control=on` for the card and holds it with
`nvidia-runtime-pm.service`. That this stops the lines is not proven. An awake idle card drew 11.9 W in one
sample, so expect pve03 to use more power. Check and apply it with the `lab-action` workflow:

1. Leave the card idle for 30 minutes. Run `playbook_check`, and record what it prints.
2. Run `playbook_apply`.
3. After 30 idle minutes, run `playbook_check` again. The expected line count is 0 to 2.

If the count stays near 60, roll back.

To roll back, set `nvidia_runtime_pm_keep_awake: false` in the role's defaults, merge, and apply the play again.

## Limits

- The card has about 4 GB. HP ships this model with 4 GB, and nouveau could not read the memory, so the first
  `nvidia-smi` read decides the model. `ollama_coder_model` in `host_vars/ollama-252.yml` is `qwen3:4b`, a choice and
  not a measurement.
- pve03 commits about three times its RAM to guests. CT 252 has 2 GiB, so a second model competes with Vault and Postgres.
- A kernel upgrade pending on pve03 needs DKMS to build for it. The role installs `proxmox-default-headers` for that,
  and it asserts that the running kernel is covered.
