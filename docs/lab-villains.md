# Lab Villains

Lab Villains break decoy containers on purpose, so you learn whether detection and recovery
work. Each villain has its own universe of decoys. No real service is a target.

| Villain | Universe | Strike | Playbook |
|---|---|---|---|
| Joker | `dc`, VMIDs 215 to 218 | one random fault on one decoy: stop, restart, or stop sshd and its socket | `ansible/playbooks/villain/joker.yml` |
| Thanos | `marvel`, VMIDs 210 to 213 | stops half the decoys, rounded down, never the last | `ansible/playbooks/villain/thanos.yml` |
| Reverse-Flash | `dc` | `broken-apt` makes apt fail, or `leave-down` stops the decoy; tests that a patch window stops and alerts | `ansible/playbooks/villain/reverse-flash.yml` |
| Clock King | `dc` | `slow-apt` points apt at a proxy that never answers, or `hold-lock` holds the package lock; tests that a patch times out | `ansible/playbooks/villain/clock-king.yml` |
| Duo | `dc` | Reverse-Flash and Clock King on two different decoys under one run id | `ansible/playbooks/villain/duo.yml` |
| Bane | `dc` | load on one decoy: `cpu-burn` spins its one core, or `mem-squeeze` holds 200 of its 256 MiB | `ansible/playbooks/villain/bane.yml` |
| Ultron | `marvel` | exhaustion on one decoy: `disk-fill` fills its 2 GB disk image, or `mem-exhaust` keeps its OOM killer firing | `ansible/playbooks/villain/ultron.yml` |

The patch faults last as long as the hold. To make `slow-apt` or `hold-lock` outlast a patch step, raise `-e villain_hold_minutes=N`. It must stay shorter than the dead-man (15 minutes by default). The undo removes the apt file and ends the held lock, even on a decoy that was never stopped.

## Network

The decoys sit on a private bridge, `vmbr66`, on `10.66.0.0/24`, with no router and no DHCP. Each decoy's
address is `10.66.0.<vmid>`, set by Terraform, so a decoy never waits on a gateway to boot. `decoy-gw-214`
is the gateway: one leg on the LAN (`192.168.50.214`), one on `vmbr66` (`10.66.0.1`). It forwards LAN
port `10<vmid>` to a decoy's sshd, and it lets a decoy start no connection. A decoy has no internet and
no route to any LAN host, Authentik and Vault included. Kuma monitors the forwarded ports. The gateway
is on the denylist and never a target.

Bring it up in this order. No step needs a host session. The runner reaches the Proxmox nodes
and nothing else, so the guest steps run through `pct` on pve03.

1. Merge the pull request that brings the decoys. They land switched off: `villain_decoys_live` in
   `environments/homelab/villain-decoys.tf` is `false`, so the apply creates nothing.
2. In lab-action, run `playbook_check` and then `playbook_apply` for
   `proxmox/configure-decoy-net.yml` (the bridge) and `backup/configure-backup-store.yml` (the backup
   exclude for 210 to 218). Each apply waits on Pedro's tap on the `lab-write` environment.
3. Merge a pull request that sets `villain_decoys_live = true`. Terraform creates the gateway and the
   eight decoys. Turned on before the bridge exists, the container creates fail.
4. Right after the apply, run lab-action `playbook_check` and then `playbook_apply` for
   `proxmox/configure-decoys.yml`, on Pedro's `lab-write` tap. From pve03 it sets `nesting=1` on 210
   to 218 and reboots each guest that runs without it, holding the villain lock. Then it pushes the
   gateway's nftables table and unit into 214 and reads back forwarding, the eight DNAT rules and
   `10.66.0.1/24`. Until it runs, the gateway has both legs and no table, and forwarding is off.
   `services/configure-decoy-gw.yml` writes the same files for a host that can SSH to 214.
5. Last, dispatch `deploy-uptime-kuma.yml` to add the monitors, on its own `lab-write` tap. Run
   before step 4, it sends eight down alerts.

## Safety rules

- **The kill switch is the repository variable `VILLAINS_ENABLED`** on `petedio-iac`, set in the
  GitHub web UI under **Settings > Secrets and variables > Actions > Variables**. A strike runs only
  while it reads exactly `true`. A missing variable is off, and a failed read is a refusal. The
  striker does not pass it, so it is a second hand. Run by hand, `guard.py` reads it through the
  GitHub API. In `lab-action.yml` it reads the job's snapshot, `VILLAINS_SWITCH_SNAPSHOT`, taken from
  the `vars` context when the job starts, because the job's token cannot read variables.
  `lab-playbook.sh` passes the snapshot with the marker `LAB_ACTION_VILLAIN=1`, and `guard.py`
  ignores a snapshot without it.
- A strike also needs `-e villain_enabled=true`, so nobody strikes by running the play bare.
- **Preflight** (`guard.py preflight`) refuses while the switch is off, during the 02:15 to 03:30
  Eastern backup window, and while any non-decoy Kuma monitor is down or pending. A strike during a
  real outage would hide it. It also refuses when Kuma returns no monitors.
- `scripts/villain/targets.txt` is the allowlist. `scripts/villain/guard.py` also refuses a
  denylisted VMID, a tier other than `decoy`, an empty list, and a `--group` other than `dc` or `marvel`.
- Each play checks two things a typo cannot fake before it acts: the container's hostname is
  `decoy-<group>-<vmid>`, and every NIC in its config sits on `vmbr66`. `villain-undo` checks both too.
- **One locked step on the node.** `villain-strike` runs on the node as one process under a kernel
  lock (`flock` on `/run/lab-villains.lock`). It checks every decoy in the universe, checks for an
  armed dead-man, arms, strikes and logs, all inside the lock. `villain-undo` takes the same lock, so
  a second strike or a manual undo waits and never lands in the middle. The kernel drops the lock
  when the process exits, so a killed run leaves none behind.
- **Live state.** Inside that step, a strike refuses while any decoy in the villain's universe is
  stopped or has sshd inactive, or while any dead-man timer is armed. So Thanos' cap of half holds
  across runs, not only within one.
- A strike arms a systemd timer on the node first (`systemd-run --collect`, so a finished unit never
  blocks the next arm). The timer runs `villain-undo` after `villain_deadman_minutes` (15), even if
  the runner dies. `villain-undo` retries sshd for a minute while a container boots.
- **The hold and the undo.** After the strike, the play holds for `villain_hold_minutes` (5) and reads
  the switch every 30 seconds. Then, in an `always` block, it undoes every victim; `villain-undo` cancels each
  victim's timer once the decoy is back. A refused strike never armed, so it undoes nothing. The undo runs when the hold ends, when you turn the switch off, and when any step fails.
  A run killed outright (Ctrl-C, a cancelled job) skips `always`. In `lab-action.yml`, a cancel
  signals only the step's shell, so the apply job's last steps stop the action's process group and
  the play's container, then run `villain_undo`. That undo puts every decoy back, including one a
  hand-run strike holds down. A failed strike runs none of these steps: the play's `always` block
  undoes what it armed. The dead-man covers the rest.
- The decoys and the gateway are excluded from pve03's nightly backup. They are throwaway.
- Vault 223 and Authentik 119 are on the denylist and never join a group.
- Only `villain/joker.yml`, `villain/thanos.yml`, `villain/bane.yml` and `villain/ultron.yml` are on
  `scripts/lab-playbooks.txt` (rounds 1 and 2).
  Adding another villain is a trust-boundary change that needs Pedro's approval in plain words.
- `lab-playbook.sh` refuses a villain playbook in a plain `playbook_apply`. Only `villain_strike`
  and `villain_undo` apply one, and only in the `apply` job, behind the `lab-write` tap.

## Run order

### From lab-action, the usual way

1. Pedro sets `VILLAINS_ENABLED` to `true` in the GitHub web UI.
2. A thread dispatches `lab-action.yml` with `action=villain_strike`, `target=joker` or `thanos`,
   and, to replay a pick, `args=seed=<digits>`. The `run` job runs the same action in check mode and
   prints the preflight and the pick. With a seed, that pick is the one the strike makes; without
   one, the strike picks again. A bad seed fails here, before the tap. The `apply` job waits for
   Pedro's tap on `lab-write`.
3. After the tap, the job strikes, holds 5 minutes and undoes. The play reads the switch snapshot
   from step 1 only, so to end the hold early, cancel the run: the job's last step puts the decoys
   back. A strike the preflight refuses, for example in quiet hours, fails and changes nothing.
4. The thread reads Kuma for the victims, or runs the scorecard below from a host that reaches Kuma.
5. `action=villain_undo` puts every decoy back, behind the same tap. It takes no seed.

### By hand, from a host

1. `ansible-playbook playbooks/villain/joker.yml --check` prints the preflight verdict and the pick,
   and touches nothing.
2. Pedro sets `VILLAINS_ENABLED` to `true`.
3. Run the play with `-e villain_enabled=true`. It strikes, holds, undoes, and prints the strike time
   and the time the undo started, taken before any victim recovers.
4. Run `scripts/villain/scorecard.py --since <struck at> --victims <vmids> --undo-at <undone at>`. It
   reads Kuma and exits non-zero when a victim was never seen down or never came back.
5. Pedro sets `VILLAINS_ENABLED` back to `false`.

A live strike writes `villain.start` and `villain.end` to the Loki stream `job=events` (`PET-959`).
To list them, query `{job="events", source="villain"}`. If Loki does not answer, the run says so
and goes on.

To end a hand-run strike early, turn `VILLAINS_ENABLED` off: the hold ends within 30 seconds and the
undo runs. To put every decoy back by hand, run the play with `-e villain_undo=true`.

Kuma checks each decoy's sshd through the gateway, at `192.168.50.214:10<vmid>` (`decoy-<group>-<vmid>`). To add them, dispatch
`deploy-uptime-kuma.yml` after step 4. Discord is not read by the scorecard; pass `--discord`.

## One real guest: `guest_bounce`

`guest_bounce` restarts one real container and reads whether Kuma saw it go down. It is not a
villain and touches no decoy. `scripts/lab-guest-bounce.py` holds the table of guests it may touch,
which is Bazarr 222 alone. Adding a guest is a trust-boundary change that needs Pedro's approval.

1. A thread dispatches `lab-action.yml` with `action=guest_bounce` and `target=222`. The `run` job
   runs the preflight and changes nothing.
2. The preflight refuses in quiet hours, when the guest's Kuma monitor is missing, duplicated, not up
   or in maintenance, when its newest beat is over 120 seconds old (a paused monitor keeps its last beat), when any other real monitor is down, and when a bounce timer is already armed.
   Run it after the apps maintenance window ends, 5:30 AM ET on Saturday, so the monitor is not muted.
3. The `apply` job waits for Pedro's tap on `lab-write`. It arms a 10-minute dead-man first
   (`systemd-run` unit `lab-bounce-<vmid>` on the node runs `pct start`, accurate to 1 second),
   shuts the guest down, holds 75 seconds and starts it. It stops the dead-man only after a start
   that exited 0 and a guest that reads running, and fails when the timer still reads active.
4. The summary line names the down and start times and whether Kuma saw the guest down. A refusal
   or a preflight failure says nothing changed. Any failure from the arm on reads the node back and
   names `guest running` and `dead-man armed`, each `yes`, `no` or `unknown`. The dead-man stays
   armed unless the start succeeded.

Cancelling the run during the hold leaves the guest stopped until the dead-man fires, about
10 minutes after it was armed.

## One DOWN guest: `guest_restart`

`guest_restart` is the repair twin of `guest_bounce`. The bounce is a drill and refuses a guest whose
monitor is down. The restart runs only while the guest's own Kuma monitor is down.
`scripts/lab-guest-restart.py` holds its table, which is Bazarr 222 alone. Adding a guest is a
trust-boundary change that needs Pedro's approval.

1. A thread, or Reflex after Pedro taps a restart card, dispatches `lab-action.yml` with
   `action=guest_restart` and `target=222`. The `run` job runs the preflight and changes nothing.
2. The preflight refuses in quiet hours, when the monitor is missing, in maintenance or up, when its
   last 3 beats are not all down (a blip), when its newest beat is over 120 seconds old, when 3 or more
   real monitors are down (a shared cause, so one guest is not restarted), when a dead-man timer is
   armed, and when the guest was restarted in the last 30 minutes. The 30-minute marker lives in
   `/run/lab-restart` on the holding node, so a node reboot or a guest that moves nodes clears it. That limit is
   accepted. A marker that cannot be read refuses.
3. The `apply` job waits for Pedro's tap on `lab-write`. It writes the marker, arms the same 10-minute
   dead-man as the bounce, shuts the guest down if it runs (with `--forceStop`, because a hung guest is the usual cause), starts it, and stops the dead-man only after
   a start that exited 0 and a guest that reads running. It then reads Kuma until two beats in a row after the start are up and the guest still runs.
4. It exits 0 only when Kuma shows the monitor up again on two beats. A guest that runs while its monitor stays down
   after 300 seconds exits 1 and says the restart did not repair it. A refusal says nothing changed. A
   failure from the arm on reads the node back and names `guest running` and `dead-man armed`.

## Round two: Bane and Ultron

Bane and Ultron each hit one decoy and hold for the usual 5 minutes, and the undo always runs.

What caps the harm:

- Each decoy has 1 core, 256 MiB and no swap, so a load stays inside the container's own limits.
- Each load runs as one process group whose leader's command line names `villain-load`. The undo
  ends that group and only that group, then removes `/var/villain-fill`.
- The decoys' disks are 2 GB raw images on pve03's `local` store, which is the node's root disk.
  Pedro chose to cap the fill rather than move the decoys (2026-12-15). Before a `disk-fill`,
  `villain-strike` refuses unless the victim's root disk is a raw image on `local` of at most 2 GB,
  the decoy has no mount point, and `/var/lib/vz` has at least 20 GB free beyond the image.
- After the cleanup, the undo runs `pct fstrim <vmid>` to hand the freed blocks back to the node. A
  failed trim is logged and leaves the space inside the capped image.
- A decoy starved by a load can refuse or hang `pct exec`. Each call gets 20 seconds, after three
  failed cleanups the undo stops and starts the decoy once, and it gives up after eight, inside the
  15-minute dead-man.
- `mem-exhaust` reaches past the decoy in one way: each OOM kill writes a cgroup OOM report to
  pve03's kernel log. It waits 20 seconds between kills, so a 5-minute hold writes about 15. That makes `mem-exhaust` about
  15 short bursts of pressure, not one sustained one.
- The undo prints whether a load was still running when it ended it. A `mem-squeeze` that the OOM
  killer ended early reads "the load had already ended".

What Kuma can see: Kuma checks only that each decoy's sshd answers through the gateway. It is
unlikely to see `cpu-burn`, `mem-squeeze` or `disk-fill`, and it sees `mem-exhaust` only if the OOM
killer takes sshd. A scorecard that reports a victim never seen down is a finding about the
monitoring, not a failed strike: the lab has no per-guest CPU, memory or disk alert for decoys.
