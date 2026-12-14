# Run a playbook on a guest with no SSH into it

To run a play on an LXC through `lab-action.yml`, add the guest to `pct_guests` in
`ansible/inventory/hosts.yml`. The runner opens SSH to the guest's node with the `lab-runner`
certificate and runs each command with `pct exec <vmid>`. The guest's sshd, its `authorized_keys`
and its `PermitRootLogin` setting play no part (PET-898).

## Add a guest

1. Give the guest's inventory entry `ansible_host` set to its **node's** address,
   `ansible_connection: community.proxmox.proxmox_pct_remote` and `proxmox_vmid`.
2. List the guest's group under `pct_guests.children`.
3. Target `pct_guests` or the guest's own group in the playbook, and add the playbook to
   `scripts/lab-playbooks.txt` after you read its tree, as for any lab-action playbook.

`authentik-119` is the first member. `access/check-pct-guests.yml` is the proof play: it runs
`id -u` in each member and fails unless the answer is `0`.

## Run it

```bash
scripts/lab-action.sh playbook_check access/check-pct-guests.yml
```

From a thread, dispatch `lab-action.yml` with `action=playbook_check` and
`target=access/check-pct-guests.yml`. Read the last line of the run log: it counts the hosts in the
recap against the hosts the play targets, so a guest that did not answer reads as a failure.

## Why this adds no reach

The certificate already gives root on pve01, pve02 and pve03, and node root reaches every guest on
the node. `lab-playbook.sh` adds `pct_guests` to its `--limit`, installs `paramiko` in the image, and
mounts the pinned node host keys at `/etc/ssh/ssh_known_hosts`. The plugin refuses a node key it
does not find there. A guest play still runs without approval in a check and waits on `lab-write`
for an apply.

## Limits

- A check runs `command` and `shell` tasks only when the task sets `check_mode: false`, so read the
  skipped count before you approve an apply.
- `ansible_become` is off for the group, because `pct exec` already runs as root. A play that
  needs another user in the guest sets `become_user` and installs `sudo` or `su` itself.
- Files a play copies into a guest travel through the node's SSH channel, so a large copy is slow.
