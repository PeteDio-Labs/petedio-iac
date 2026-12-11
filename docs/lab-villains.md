# Lab Villains

Lab Villains break decoy containers on purpose, so you learn whether detection and recovery
work. Each villain has its own universe of decoys. No real service is a target.

| Villain | Universe | Strike | Playbook |
|---|---|---|---|
| Joker | `dc`, VMIDs 215 to 218 | one random fault on one decoy: stop, restart, or stop sshd | `ansible/playbooks/villain/joker.yml` |
| Thanos | `marvel`, VMIDs 210 to 213 | stops half the decoys, rounded down, never the last | `ansible/playbooks/villain/thanos.yml` |

## Network

The decoys sit on a private bridge, `vmbr66`, on `10.66.0.0/24`, with no router and no DHCP. Each decoy's
address is `10.66.0.<vmid>`, set by Terraform, so a decoy never waits on a gateway to boot. `decoy-gw-214`
is the gateway: one leg on the LAN (`192.168.50.214`), one on `vmbr66` (`10.66.0.1`). It forwards LAN
port `10<vmid>` to a decoy's sshd, and it lets a decoy start no connection. A decoy has no internet and
no route to any LAN host, Authentik and Vault included. Kuma monitors the forwarded ports. The gateway
is on the denylist and never a target.

Bring it up in this order:

1. Run `ansible/playbooks/proxmox/configure-decoy-net.yml` on pve03 **before** the merge that creates the
   containers. A merge applies Terraform and does not run Ansible, and the containers attach to `vmbr66`.
2. Run `ansible/playbooks/backup/configure-backup-store.yml` from this branch **before** the merge too,
   so pve03's nightly stop-mode job already excludes 210 to 218. A host session runs it, because
   lab-action runs only `main`. If it slips, dispatch `playbook_apply` for it right after the merge
   and before 02:45 Eastern.
3. Merge the pull request. Terraform creates the gateway and the eight decoys.
4. Run `ansible/playbooks/services/configure-decoy-gw.yml`, then the lxc-features play for pve03.
5. Run `scripts/deploy-uptime-kuma.sh` to add the monitors.

## Safety rules

- **The kill switch is the repository variable `VILLAINS_ENABLED`** on `petedio-iac`, set in the
  GitHub web UI under **Settings > Secrets and variables > Actions > Variables**. A strike runs only
  while it reads exactly `true`. A missing variable is off, and a failed read is a refusal. The
  striker does not pass it, so it is a second hand.
- A strike also needs `-e villain_enabled=true`, so nobody strikes by running the play bare.
- **Preflight** (`guard.py preflight`) refuses while the switch is off, during the 02:15 to 03:30
  Eastern backup window, and while any non-decoy Kuma monitor is down or pending. A strike during a
  real outage would hide it. It also refuses when Kuma returns no monitors.
- `scripts/villain/targets.txt` is the allowlist. `scripts/villain/guard.py` also refuses a
  denylisted VMID, a tier other than `decoy`, an empty list, and a `--group` other than `dc` or `marvel`.
- Each play checks two things a typo cannot fake before it acts: the container's hostname is
  `decoy-<group>-<vmid>`, and every NIC in its config sits on `vmbr66`. `villain-undo` checks both too.
- **Live state.** A strike refuses while any decoy in the villain's universe is stopped or has sshd
  inactive, or while any dead-man timer is armed on the node. So two runs never stack, and Thanos'
  cap of half holds across runs, not only within one.
- A strike arms a systemd timer on the node first (`systemd-run --collect`, so a finished unit never
  blocks the next arm). The timer runs `villain-undo` after `villain_deadman_minutes` (15), even if
  the runner dies. `villain-undo` retries sshd for a minute while a container boots.
- **The hold and the undo.** After the strike, the play holds for `villain_hold_minutes` (5) and reads
  the switch every 30 seconds. Then, in an `always` block, it undoes every victim and cancels the
  timers. The undo runs when the hold ends, when you turn the switch off, and when any step fails.
  A run killed outright (Ctrl-C, a cancelled job) skips `always`; the dead-man covers that case.
- The decoys and the gateway are excluded from pve03's nightly backup. They are throwaway.
- Vault 223 and Authentik 119 are on the denylist and never join a group.
- The playbooks are not on `scripts/lab-playbooks.txt`. Adding them is a trust-boundary change
  that needs Pedro's approval in plain words.

## Run order

1. `ansible-playbook playbooks/villain/joker.yml --check` prints the preflight verdict and the pick,
   and touches nothing.
2. Pedro sets `VILLAINS_ENABLED` to `true`.
3. Run the play with `-e villain_enabled=true`. It strikes, holds, undoes, and prints the strike and
   undo times.
4. Run `scripts/villain/scorecard.py --since <struck at> --victims <vmids> --undo-at <undone at>`. It
   reads Kuma and exits non-zero when a victim was never seen down or never came back.
5. Pedro sets `VILLAINS_ENABLED` back to `false`.

To end a strike early, turn `VILLAINS_ENABLED` off: the hold ends within 30 seconds and the undo
runs. To put every decoy back by hand, run the play with `-e villain_undo=true`.

Kuma checks each decoy's sshd through the gateway, at `192.168.50.214:10<vmid>` (`decoy-<group>-<vmid>`). To add them, a host session runs
`scripts/deploy-uptime-kuma.sh` after the merge. Discord is not read by the scorecard; pass `--discord`.

Round two, not built: Bane (capped synthetic load on one decoy) and Ultron (disk and memory exhaustion on a decoy).
