# GOTCHAS — hard-won patterns for this stack

Carry-forward lessons. Every story that hits a new one appends here (Definition of Done).

Claude Code loads the short form of each gotcha from `.claude/rules/`, by path: a
session gets `terraform.md` when it reads a file under `environments/` or `modules/`,
`ansible.md` under `ansible/`, `ci.md` under `.github/`, `scripts.md` under `scripts/` or
`tools/`, and `general.md` at start. This file holds the narratives. To add a gotcha,
write its section here and add a one-line rule to the matching rules file, citing the
section heading. History sections for systems that are gone get no rule.

## Proxmox / bpg

- **bpg import never round-trips** `operating_system.template_file_id`, `features`,
  `initialization.user_account`. Always `lifecycle { ignore_changes = [...] }` them,
  or every plan shows phantom drift.

- **Brownfield-capturing a community-scripts LXC diverges from the greenfield module
  defaults — match it exactly or the import is NOT a no-op** (PET-122, Nexus 106). A
  "Docker LXC" created by the community-scripts installer (not by `modules/proxmox-lxc`)
  differs in ways that each force a destroy/recreate or a live-behaviour change if you
  don't match them: (a) its NIC is named **`eth1`**, not `eth0` — renaming recreates the
  interface (new MAC, network blip) → `network_interface_name`; (b) **pin the running
  `hwaddr`** via `mac_address` so the import doesn't rely on computed-value preservation;
  (c) it sets **no** `nameserver`/`searchdomain` (inherits the host resolv.conf) — render
  no `dns` block (`dns_servers = []`) or the plan writes resolver config into a live host;
  (d) host-path **bind mounts** (`mp0 /mnt/pete/… -> /…`, e.g. Nexus's NFS-backed blob
  store) and the raw `lxc.idmap`/`apparmor` lines are set out-of-band on the node — bind
  mounts hit the **same `root@pam` API restriction as features**, so the token can't manage
  them; keep `mount_point` in `ignore_changes`. (e) **bpg round-trips `idmap` and `console`
  on import** — they are NOT invisible raw `lxc.*` config (only the apparmor line is). An
  unaware first plan tries to **strip the idmap** — on CT106 that mapping (host 200 ↔
  guest 200) is what makes the NFS blob store writable in-guest — so both sit in
  `ignore_changes` too. Read the live config read-only first
  (`scripts/proxmox-ro-config.sh <node> <vmid>`) and expect only **cosmetic**
  `description`/`tags` diffs after import, plus state-side noise (`+ vm_id`, `+ timeout_*`
  — provider attributes import doesn't populate, not API mutations). The CT106 import runbook, `docs/runbooks/registry-import.md`, was removed with the dead registry (PET-778); read it with `git show 63d6909^:docs/runbooks/registry-import.md`.

- **More brownfield divergences, from the Authentik capture** (PET-123, LXC 119): not every
  captured LXC is a community-scripts box, but the same "match it exactly" rule applies to
  whatever the live config shows. Two new ones beyond the Nexus list: (a) **`net0
  firewall=1`** — the module's NIC firewall defaults off, so a live container with the
  Proxmox NIC firewall ON needs `network_interface_firewall = true` or the import plans to
  **disable the firewall on a live host**; (b) a container that sets a **`nameserver` but no
  `searchdomain`** (e.g. CT119) needs `dns_servers=[…]` **with** `dns_domain = ""` — the
  module renders `domain = null` when empty so it doesn't write a searchdomain that wasn't
  there. Also set `os_type` to the live `ostype` (CT119 is `ubuntu`, not the `debian`
  default). Full procedure: `docs/runbooks/authentik-import.md`.

- **Proxmox API tokens can't set LXC `features{}`.** The API enforces a hardcoded
  `user == root@pam` check for features other than bare `nesting`; an API token's
  username is `root@pam!tokenid`, not `root@pam`, so it fails — even for a PVEAdmin
  token. **Workaround:** TF creates the LXC *without* a `features{}` block; Ansible
  (or `pct set <id> --features nesting=1,keyctl=1` over ssh-as-root) sets them
  out-of-band. Keep `features` in `ignore_changes`.
  - ⚠ **The Ansible that line names did not exist until PET-378.** For a year the real
    mechanism was three one-off scripts for three named containers
    (`scripts/lxc-features-{232,235,241}.sh`), so a container created any other way got
    nothing — and because `features` is in `ignore_changes`, no plan ever said so.
    A survey on 2026-09-09 found **four of eighteen containers with no features at all**
    (109, 231, 237, 245) and one with half (236). CT 237 had been created that same day
    through the documented process. **Declare it instead:**
    `ansible/roles/lxc-features/defaults/main.yml` names every container's intended
    features, and `playbooks/proxmox/configure-lxc-features.yml` converges them.
  - ⚠ **`pct set --features` REPLACES the whole string, it does not merge.** Setting
    `nesting=1,keyctl=1` on a container carrying `mount=nfs` silently drops the mount
    flag. Always pass the union of what is there and what you want.
  - ⚠ **`pct config` is not proof.** `features` only takes effect at container start, so
    a container can declare `nesting=1` and be running without it. The declared and the
    running state are read from two different places:
    - declared → the `features:` line of `pct config <vmid>`
    - running  → `/var/lib/lxc/<vmid>/config` and `.../rules.seccomp`, both of which
      Proxmox regenerates on every `pct start`. `nesting=1` writes
      `lxc.apparmor.allow_nesting = 1` into the config; **`keyctl=1` is an ABSENCE** —
      PVE implements it by deleting the `keyctl errno 38` line from `rules.seccomp`
      (`PVE/LXC.pm`), so reading that marker the obvious way inverts every result.

- **Missing `nesting=1` breaks systemd unit sandboxing, and the symptom depends on the
  systemd version (PET-377 / PET-378).** Without it the generated AppArmor profile carries
  `deny mount -> /proc/,` and `deny mount -> /sys/,`, so a unit that builds a mount
  namespace cannot start. Measured across ten Debian 13 / systemd 257 containers on pve03,
  same kernel and PVE build: `nesting=1` present → `tmp.mount`, `dev-mqueue.mount` and
  `run-lock.mount` **active, 10 of 10**; no features → the same three **failed, 3 of 3**.
  CT 236 isolates the flag — `nesting=1` with no keyctl, mount units healthy.
  - On **systemd 252** (Debian 12) the same denial kills **`systemd-logind` itself** with
    `226/NAMESPACE`, and every SSH login then waits 25 s for a logind that never answers.
    CT 109 is the lab's only systemd-252 container with no features and the only one with a
    dead logind; 104, 105 and 110 are the matched controls (same Debian, same systemd,
    features present, logind healthy).
  - ⚠ **The healthy featureless containers are not counterexamples**, and reading them as
    such cost a day. 231/237/245 run systemd 257, which survives the denial and only fails
    the mount units. Comparing 109 against 104 alone — both Debian 12 — hid the variable
    that mattered. **When two hosts differ in the thing you suspect but agree on the
    outcome, check what else differs before discarding the hypothesis.**

- **A new `proxmox-lxc` module also goes in `pool_lxc_members`, and nothing fails when it
  doesn't** (PET-590, PET-592). `environments/homelab/pool.tf` maps every container's
  `vm_id` into the `homelab` pool. A module left out of the map plans clean, applies clean and
  drifts silently, because the pool's only job is to account for every container. It drifted
  three times: authentik-119 and runner-233, then tailscale-244 and minio-data-245, then
  usaa-238, which Codex caught on round 2 of
  [petedio-iac#424](https://github.com/PeteDio-Labs/petedio-iac/pull/424). Add the entry in the
  same PR as the module, along with the container's `lxc-features` entry, and count modules
  against map entries before you ask for review.

- **The loop reads live LXC config read-only — never with the mutation token.** Brownfield
  captures need the running `pct config` so the import plans as a no-op; the loop is
  author-only and must not guess specs on live hosts. `scripts/proxmox-ro-config.sh
  <node> <vmid>` GETs the config with a separate `PVEAuditor` token (`petedio@pam!loop-ro`,
  read-only, from Vault `kv/services/agent-loop`, deleted by PET-890 on Pedro's run of `scripts/retire-dead-services-vault.sh`) — distinct from the full
  `petedio@pam!petedio` mutation token at `kv/iac/proxmox`. `apply`/`import`/state edits
  stay operator-only. See `docs/runbooks/loop-proxmox-readonly.md`.

- **Target the correct node endpoint.** bpg reads the PVE version from the endpoint
  and version-gates fields. Both survivors run 9.2.11 today, and `proxmox_endpoint`
  defaults to pve02 (`.11`); `.10` is pve03. Either answers for the cluster, but point
  at the node where the resources live when a version-gated field misbehaves.

- **Scoped API tokens use `--privsep 1` + an explicit ACL** (PET-55). A privsep token
  has its OWN permissions, independent of the user — and NONE until you grant them:
  `pveum acl modify / --tokens '<user>@pam!<id>' --roles PVEVMAdmin,PVEDatastoreUser`.
  That pair covers the IaC's VM/CT lifecycle + disk allocation while staying narrower
  than a `PVEAdmin@/` bootstrap token. Prove the new token refreshes clean BEFORE
  seeding it to Vault (the old token is the only fallback), and revoke the old one only
  after a CI apply is green.

- **History (pve01, dead 2026-09-03) — on pve01 the LAN/uplink bridge was `vmbr1`, NOT
  `vmbr0`.** On both survivors the LAN is `vmbr0`; this bites only when replaying a config
  recovered from pve01. `vmbr0` = `eno1`, a
  separate segment with no gateway — a container on it has an IP but cannot ARP the
  gateway (outbound 100% loss, DNS fails). `vmbr1` = `eno2`/`eno3`, where the
  working containers live. **Do NOT copy net config from a pve02 container** — on
  **pve02 the LAN bridge IS `vmbr0`** (single NIC `enp0s31f6`, VLAN-aware), the
  opposite of pve01. So `bridge` is per-node: `vmbr1` for pve01 resources, `vmbr0`
  for pve02. Discovered 2026-06-02 standing up the fresh MinIO (.221).

## Cluster + storage — pve02 + pve03 + QDevice (post 2026-09-03)

> **The next four bullets are pve01's R620.** That machine died on 2026-09-03 — its PERC H710
> failed electrically (`vault/Incidents/2026-09-03-rack-loss.md`) — so nothing below applies
> to a node you can reach. They stay because the next R620 will do the same things, and each
> one cost hours the first time.


- **Seven drives faulting in lockstep is the controller, not the drives — and a controller
  missing from inventory is not necessarily dead.** On 2026-08-28 pve01's SEL showed all seven
  drives `operating normally` then all seven `Fault detected` ~95 s later, twice; the H710 Mini
  was absent from both the hardware and firmware inventories and logged `Integrated RAID
  Controller 1 on NULL`. That looks exactly like a dead card. **It was a poorly seated one** —
  reseating it brought all seven drives back and the array imported with `/mnt/media` intact.
  It is a mezzanine card flat under two blue latches, not a PCIe card in a riser, so it seats
  unevenly. Reseat and cold-boot before ordering parts; a live card reports a firmware version
  in `Overview → Server → System Inventory`. RAID config lives on the disks, so import foreign
  VDs and **never create new ones**.

- **An open chassis stops an R620 booting, and fabricates drive faults.** With the cover off,
  pve01 reports `Server Status: ON` while drawing **0 Watts**; every power command appears to
  succeed and does nothing. It also logs seven simultaneous "Fault detected on drive N in disk
  drive bay 1" entries and `RAC0501: There are no physical disks to be displayed` — none of
  them real. The SEL says `The chassis is open while the power is on`. **Read the SEL before
  believing any storage fault on this machine.** Cost hours on 2026-08-28.

- **A LOM answering ping is NOT proof the host is running.** pve01's NICs stay powered from
  the standby rail via NC-SI, so both bridges answer IPv6 link-local with the machine at zero
  watts. The distinguishing test is TCP: a running host answers *something*. ICMPv6 replies
  with ports 22 and 8006 silent on both bridges means the host is down — go to iDRAC, not to
  the network.

- **iDRAC on pve01 is at `192.168.0.120`, the factory default, and is invisible to every
  normal scan.** It is on neither `.50` nor `.86` and answers no NDP multicast, so subnet
  sweeps find nothing. Reach it by aliasing the Mac onto that subnet
  (`sudo ifconfig en0 alias 192.168.0.240 255.255.255.0`). It is iDRAC7 **Enterprise**, so
  Virtual Console works — set Plug-in Type to HTML5 first or Launch downloads a Java `.jnlp`.
  pve01 is VGA-only and there is no VGA monitor here, so **this is the only way to see its
  screen**. Diagnose pve01 at iDRAC first, network second.

- **`.50` is NATed behind `.86`, so the two networks are nested, not isolated.** `.50` → `.86`
  works; `.86` → `.50` does not. Verified 2026-08-28 from pve02 (no `.86` leg, reached
  `.86.140:32400`) and from mission-control (`.86`-only, reached nothing on `.50`). This
  corrects `vault/Hosts/004-pete-pi.md`, which claims the `.86` leg is the only path to plex —
  it is not. **Pete-Pi is the jump host** from `.86` into `.50`: `ssh -A -i
  ~/.ssh/id_ed25519_pete_pi_2 pedro@192.168.86.46`. It also advertises both subnets on the
  tailnet — `tailscale-244` died with pve01 and pete-pi-1 took its routes
  (`tailscale.tf` was removed; verified `tailscale status` 2026-09-10).

- **`startup` is not declared in TF, so an apply strips it — keep it in `ignore_changes`.**
  Boot order and up/down delays are set on the node with
  `pct set <id> --startup order=N,up=S,down=S`. `modules/proxmox-lxc` declares no `startup`
  block, so without the `ignore_changes` entry the next apply-on-merge silently removes the
  ordering. Same class as `features` / `mount_point` / `idmap`: set out-of-band, ignored in
  state. The order is load-bearing on a cold start — postgres-231 must precede the apps
  holding connections to it. The boot-order tables in `docs/runbooks/lab-move.md` are pve01's;
  read the live order with `pct config <id> | grep startup` on each node before trusting one.

- **The cluster is two nodes plus a QDevice on pete-pi-1: 3 votes, quorum 2.** One node
  and the QDevice are quorate, so either node can be down without the other going read-only.
  `pvecm status` must show `A,V` on the QDevice line — `A,NV` means it is registered and
  votes for nobody (see `proxmox-ops`). Before the QDevice existed the cluster was
  `Expected votes: 2, Quorum: 2`, so a lone survivor was inquorate: `/etc/pve` mounted
  read-only and `pct start` refused every guest, and the only way out was `pvecm expected 1`
  on the survivor. Keep that command for the case where the QDevice is ALSO unreachable —
  never while the other node may be alive, which is how you split-brain.

- **pve03's NFS mounts from pve02 dictate power order.** pve02 exports `/mnt/media` and
  `/mnt/downloads` (ZFS) to pve03 only, and the arr stack there binds them with `shared=1`.
  A hard mount against a dead server never times out, so: **pve03 down first, pve02 down
  last; pve02 up first, pve03 second.** While pve02 is down the arr apps answer 200 and
  import nothing — `sonarr answered 200 for hours after the outage while holding 171 file
  records for files that no longer existed` is why `lab-verify.sh` probes the mounts, not
  the HTTP status. The lesson that survives from the old direction: a service that reads a
  mount it lost keeps serving its last view — verified 2026-08-29 on the registry, where
  `pct restart 106` left zot running with the empty catalog it started with. Restart the
  process that holds the file handles, not the guest.

- **pve02 + pve03 share `/etc/pve/storage.cfg`** — a storage entry without an explicit
  `nodes <name>` line is offered on BOTH nodes. Always scope node-local storage with
  `nodes pve02` / `nodes pve03`. pve02 has `local-lvm` (thin); pve03 has only the `local`
  directory store, so a `datastore_id` that works on one node fails on the other.

- **Stale node-name pin = silently "disabled" storage.** pve02 was once named `pete`;
  a `network-storage` entry pinned to `nodes pete` showed `disabled` in `pvesm status`
  forever (no such node). If a storage is mysteriously disabled, check its `nodes`
  line against `ls /etc/pve/nodes/`.

- **`content` must match what the storage actually is.** That same `network-storage`
  was declared `content rootdir,images` but its VG held plain ext4 filesystem LVs
  (NFS export mounts), not Proxmox image volumes — Proxmox would have tried to carve
  VM disks into a filesystem. Filesystem-mount LVs → register as a `dir` storage on
  the mountpoint, not as `lvm`.

- **A `dir` storage on an NFS mount point without `is_mountpoint` fills the node's root
  disk when the mount drops (PET-529).** The backup share mounts with `nofail`, so a boot
  that cannot reach ollama-host leaves `/mnt/ollama-backups` an ordinary directory, and
  Proxmox still reports `ollama-backups` as `active`. vzdump wrote every nightly archive there
  from 2026-09-14 until pve02's root disk held 0 bytes free. The full disk then left 110, 233
  and 236 on `lock: snapshot-delete`, so their backups failed too. `roles/backup-store` asserts
  the mount is NFS, but only when the role runs, never at boot. With `is_mountpoint yes`,
  Proxmox reports the store inactive while the path isn't mounted, and the job fails instead.
  A one-time cleanup script, since removed, read the stranded
  files through a bind mount of `/`, because a mount over the directory hides them.

- **pve02 is the homelab NFS file server — it is load-bearing, not idle.** Since the
  2026-09-04 rebuild it exports exactly two things, `/mnt/media` and `/mnt/downloads`, to
  `192.168.50.10` (`exportfs -v`). The three exports it used to carry —
  `/mnt/{nexus-data,backups,shared}` — did **not** survive: the `nexus-data` LV is gone,
  which is the second reason registry-106 cannot come back as it was (PET-389), and the
  Uptime Kuma backup that targeted `/mnt/backups` has skipped every run since (PET-386).
  Grep the estate for consumers before touching `nfs-server` on pve02.

- **The bridge numbers are INVERTED between the two nodes.** This is the single easiest way to
  strand a container:

  | | `vmbr0` | `vmbr1` |
  |---|---|---|
  | **pve01** (dead 2026-09-03) | `.86` Google mesh (no host IP) | `.50` LAN — `192.168.50.10` |
  | **pve02** | `.50` LAN — `192.168.50.11` | the dead VXLAN leg (`vxlan86`); nothing behind it |
  | **pve03** | `.50` LAN — `192.168.50.10` | *(does not exist)* — the `.86` presence is `wlo1`, `192.168.86.244` |

  Between the two survivors the LAN is `vmbr0` on both, so a plain `pct migrate` lands on the
  right network. The trap now bites when you **replay a config recovered from pve01**
  (`.agent/pve01-recovery/`): its `bridge=vmbr1` means the LAN there and nothing here.
  `pct migrate` moves a container without rewriting its bridge, so set it as part of the
  move, before starting it on the target:

      pct stop <id>; pct migrate <id> <target>
      pct set <id> -net0 name=eth0,bridge=<right one>,hwaddr=<KEEP IT>,...
      pct start <id>

  Keep the original `hwaddr` — DHCP reservations and firewall rules are keyed on it. This bit
  flaresolverr (102) during the PET-311 move to pve01 and is why `runner.tf` and `media.tf`
  both carry the warning inline.

- **A ping to the `.86` mesh from pve02 does NOT mean pve02 is on the `.86` network.** `.50` is
  NATed behind `.86`, so `.50 → .86` succeeds outbound and proves only that the gateway forwards.
  Whether a container on that node can *hold* a `.86` address is an L2 question, and the
  discriminator is **ARP**, not ICMP:

      arping -c2 -I vmbr0 192.168.86.1     # from pve02: zero replies -> no L2 path

  Beware the near-miss: `arping 192.168.86.140` (plex) DOES answer from pve02, because plex is
  dual-homed and its `.50` NIC replies for its `.86` address (Linux ARP flux, `arp_ignore=0`).
  The reply's MAC gives it away — it is the `.50` interface's. Always arping the **gateway**,
  which exists on one segment only.

  Consequence: a node needs a wired port on the mesh to serve mesh clients directly. pve02 has
  one, a USB-Ethernet adapter bridged as `vmbr2` (`roles/mesh-usb-bridge`), and plex-gpu 236
  holds its only NIC there at `192.168.86.236` (PET-504). pve03 has only `wlo1`, so it carries
  the Palworld NAT instead. See `vault/Systems/plex-on-the-mesh.md`.

- **`pct migrate` refuses a container that has a snapshot**, with
  `can't migrate local volume '...': non-migratable snapshot exists`. It aborts in about two
  seconds having changed nothing — but if you stopped the guest first, it is now **down** and
  stays down until you start it again. Check `pct listsnapshot <id>` BEFORE stopping anything,
  and restore service first and think second. Hit on 112, the Cloudflare tunnel, which carried a
  six-month-old snapshot named `asdf`; the tunnel is every public hostname, so the cost of
  finding out the slow way is an outage of everything.

- **History — the VXLAN anchored on pve01 and died with it (2026-09-03).**
  `archive/configure-mesh-vxlan.yml` and `roles/mesh-vxlan` are superseded by pve02's wired mesh adapter
  (`roles/mesh-usb-bridge`); the VXLAN leg was removed from 236 in PET-332. The mechanism is kept because it worked and the MTU
  and gateway traps are general. **A node with one NIC can still hold an address on a network
  it has no cable to.** pve02 has a single port, on `.50`, and the TVs live on the `.86` mesh — which `.50` cannot be reached from,
  since `.50` is NATed behind `.86`. The fix needed no hardware: a **VXLAN** wraps mesh Ethernet
  frames in ordinary UDP addressed pve02 → pve01, and pve01 — which *is* cabled to the mesh —
  unwraps them into its own mesh bridge (`vmbr0`, port `eno1`). pve02 gets `vmbr1` backed only by
  the tunnel. The inner frame is never rewritten, so this is a real layer-2 presence: no NAT, no
  proxy, no custom access URLs, native client discovery, and the consumer mesh router needs no
  configuration at all. Managed by `ansible/playbooks/archive/configure-mesh-vxlan.yml`.

  Two things to get right, both of which fail quietly:

  - **MTU.** VXLAN spends 50 of the underlay's 1500 bytes on headers, so the guest leg runs at
    **1450**. Leave it at 1500 and small packets pass while large ones vanish — it reads as an
    application bug, not a network one.
  - **Don't give the second leg a gateway** unless you mean to move the default route. 236 keeps
    its default on `.50` so the NFS media path is unchanged, and reaches `.86` as a
    directly-connected route. A gateway on both legs installs two default routes.

  The verification that actually proves it is ARP to the **gateway**, plus one better signal: the
  mesh router handed 236 an IPv6 address from its own advertisements, which only happens across a
  genuine L2 link.

- **`systemctl stop` is not `systemctl disable`, and the difference is a reboot.** When plex-gpu
  took over, 103 was stopped by hand — but left enabled, so the next container reboot would have
  put two Plex servers back on the network, with clients silently landing on whichever they saw
  last. Worse, the `plex` role hardcoded `enabled: true, state: started`, so the next
  `configure-media` run would have done the same thing sooner. Which server serves is now a
  variable (`plex_primary`) enforced by `plex-primary.yml`, and it sets **both** state and enabled.
  Any "temporarily turn this off" that is not also `disable`d is a pause, not a decision.
  103 died with pve01 on 2026-09-03, so `-e plex_primary=plex` cannot work any more;
  `plex-primary.yml` only asserts that 236 is running (PET-354).

## MinIO S3 state backend

- Needs `use_path_style = true` + all four `skip_*` flags
  (`skip_credentials_validation`, `skip_region_validation`, `skip_metadata_api_check`,
  `skip_requesting_account_id`). `region` is required by Terraform but ignored by MinIO.
- **S3-native locking** (`use_lockfile = true`, PET-105) — a conditional `If-None-Match`
  PUT of a `.tflock` object beside the state key, which modern MinIO supports. There is
  no DynamoDB table and none is needed. **Bucket versioning is still the safety net** —
  enable it (`mc version enable <alias>/<bucket>`) so a corrupt state can roll back.
- Backend creds come from `AWS_ACCESS_KEY_ID` / `AWS_SECRET_ACCESS_KEY` in your local
  environment. **CI sources every credential from Vault** — the four static Actions
  secrets were deleted in PET-29. Never inline creds in `backend.tf`.

## CI / runner

- The runner must live **inside** the homelab — a GitHub-hosted runner cannot route to
  `192.168.50.0/24` (Proxmox API + MinIO). `runs-on: [self-hosted, linux, x64, homelab]`.
- **Chicken-and-egg:** the runner is declared in `runner.tf`, but the first CI run needs
  a runner that doesn't exist yet. Break it by applying the runner LOCALLY once
  (`terraform apply -target=...container.runner`) + Ansible-registering it, then let CI
  take over.

## A Vault 403 says `permission denied` and means four different things (PET-355)

Bringing one new CD workflow up cost three failed deploys, because every cause returns
the identical body:

```
failed to retrieve vault token. code: ERR_NON_2XX_3XX_RESPONSE,
message: Response code 403 (Forbidden), vaultResponse: {"errors":["permission denied"]}
```

- **Wrong mount path.** The GitHub JWT backend is mounted at `jwt-github`, and
  `vault-action` posts to `auth/jwt/login` when `path:` is unset. Nothing is mounted
  there, so Vault refuses.
- **Wrong audience.** The roles bind `https://github.com/PeteDio-Labs`, and
  `vault-action` sends its own default when `jwtGithubAudience:` is unset.
- **Claim mismatch.** `bound_claims` does not match the token's `repository` or `ref`.
- **Missing or misnamed policy.**

**Read the audit log first, not the role.** `/opt/vault/logs/vault_audit.log` on 223
records the path Vault actually received, which is the only place the mount mistake is
visible. Filter for errors rather than for a path you assume:

```bash
pct exec 223 -- grep -a '2026-09-09T18:3' /opt/vault/logs/vault_audit.log \
  | python3 -c 'import json,sys
for l in sys.stdin:
    d=json.loads(l)
    if d.get("error"): print(d["time"][:19], d["request"]["path"], d["error"][:120])'
```

That printed `auth/jwt/login | permission denied` and ended the search. Auditing the
role first found nothing, because the role was correct all three times.

⚠ **Diff a new `vault-action` block against a working sibling line by line** before
debugging it. `petedio-water-fast`'s deploy is the reference and carries the warning
inline: `path: jwt-github # non-default mount — must be explicit or Vault 403s`. All
three defects were visible in that one diff; auditing the block against the playbook's
requirements instead found one at a time, over three merge-and-watch cycles.

## `runs-on: [self-hosted, homelab]` also matches the arm64 pi (PET-355)

Three runners carry `homelab`: runner-232 and runner-233 are x64, pete-pi-1 is arm64.
A job that does not pin the architecture lands on whichever is free.

The visible failure is `docker: permission denied` on the socket, and that is the lucky
outcome. **A job that compiles a binary on the runner and copies it to an amd64
container would build arm64, install it cleanly, and leave a service that cannot
execute** — a green deploy and a dead process. Pin
`runs-on: [self-hosted, linux, x64, homelab]`, as `petedio-water-fast` does.

## `become_user` needs sudo, and the minimal LXC template has none (PET-355)

`become_user` defaults to sudo. Containers built from the module's default Debian
template have no sudo unless a play installs it, so the task dies with
`/bin/sh: 1: sudo: not found` and `rc=127`.

`su` is not the fallback: service accounts here are created with
`shell: /usr/sbin/nologin` on purpose, and `su` refuses them.

**Use `runuser -u <user> -- <cmd>`.** It is in util-linux, is already present, and drops
to a nologin account without PAM. Verified on media-dash-237:

```
$ runuser -u mtrace -- id
uid=999(mtrace) gid=991(mtrace) groups=991(mtrace)
```

Running the check as root instead is the tempting fix and proves nothing — the point of
running as the service user is that it exercises the key's file mode.

## Scheduled workflows do not fire near their cron (PET-363)

`petedio-media-iac` declares `cron: "22 8 * * *"` and its run was created at `13:00:09`
UTC — four hours and thirty-eight minutes late. `petedio-iac`'s last three scheduled
runs landed at 12:57, 12:51 and 14:14, never near its declared 08:17.

GitHub delays these heavily and then releases them together, so **a stagger expressed in
cron minutes buys nothing**: eleven repos spaced five minutes apart still arrive inside
about forty minutes of each other. Spacing the crons is still right for the case where
they do fire on time, but do not rely on it to keep jobs off a contended runner.

## Uptime Kuma's `applyExisting` does not attach to existing monitors (PET-374)

- **`add_notification(isDefault=True, applyExisting=True)` created the channel and left
  all 19 monitors unattached.** The provisioner's own check caught it; without that check
  it would have shipped as a working alerting system wired to nothing. Set
  `notificationIDList` per monitor with `edit_monitor`, and keep a check that counts
  monitors with nothing attached and fails on any it finds. A monitor that notifies
  nobody looks exactly like one that does.

- ⚠ **`notificationIDList` has two shapes.** It is a **list** of ids on this Kuma
  (`[1]`), and a **dict** keyed by id in other versions and in `uptime-kuma-api`'s own
  docstrings. Assuming either crashes on the other — assuming dict gives
  `'list' object has no attribute 'get'`, and it is also what made the check report
  monitors unattached when they were already bound. Normalise both.

- **The provisioning config is deleted after each run**, so a later script cannot read
  credentials from `/root/.kuma-provision.json`. Get them from
  `kv/services/uptime-kuma` instead.

- **The socket cache lags the database.** `get_monitors()` right after a delete still
  returned the old count. `sqlite3 /opt/uptime-kuma/data/kuma.db` is authoritative:
  `SELECT COUNT(*) FROM monitor; SELECT COUNT(*) FROM monitor_notification;`

## Discord: an app can DM you with no shared server (PET-375)

- **`users.fetch(id).createDM().send()` works from a bot in zero guilds**, unprompted,
  with no DM opened first. Verified 2026-09-09 against `GET /users/@me/guilds` returning
  a count of 0. The documentation does not promise this, which is not the same as
  forbidding it — read it as describing what is guaranteed rather than what is permitted,
  and test rather than infer.

- **A user-installed app is `integration_types: [1]`** with `contexts: [0, 1, 2]`;
  `PRIVATE_CHANNEL` is only available to commands that declare it. The user context
  grants `applications.commands` and nothing else. Confirm the install actually happened
  with `GET /applications/@me` → `approximate_user_install_count`, which is separate from
  the command being registered.

- ⚠ **`Partials.Channel` is required to receive DMs.** Without it discord.js drops
  `messageCreate` for a DM channel it has not cached, so an app that lives only in DMs
  silently receives nothing — a failure indistinguishable from the privileged intent
  being off.

- **`GATEWAY_MESSAGE_CONTENT_LIMITED` is sufficient.** Toggling Message Content on for an
  app under 100 servers sets the *limited* flag, not the full one, and login succeeds.
  A check that tests for the full flag reports a failure that will not happen.

- **Defer before doing slow work.** Discord kills an interaction unacknowledged for three
  seconds; `deferReply` buys fifteen minutes. tracerr crosses six hosts over SSH, so
  without the defer the user sees "The application did not respond" while the work
  succeeds unseen.

## Vault unseals itself through AWS KMS (replaces the PET-373 watchers)

- **Vault 223 holds no unseal key.** Its `seal "awskms"` stanza names one KMS key, and a start
  reopens it in about four seconds. The Pi timer and the Mac launchd agent are retired. The
  Shamir key is a recovery key now: it can create a root token and cannot unseal. The Mac Keychain
  item `vault-unseal-key` is the emergency key; the Pi file is a second copy. The procedure
  is `docs/runbooks/vault-kms-seal.md`; the history of the watchers is in the PET-373 notes in
  the vault repo and in `vault/Incidents/2026-09-09-vault-sealed-nine-hours.md`.
- **`seal "shamir" { disabled = "true" }` is refused by Vault 2.0.1** ("shamir seals cannot be
  set disabled"). The Shamir to KMS migration needs only the `seal "awskms"` stanza, then one
  `PUT /v1/sys/unseal` with `migrate: true`. An attempt with the disabled block failed on
  2026-11-18 and left Vault down for about six minutes until the Mac watcher reopened it.
- **The AWS user is pinned to the lab's public address.** A new address leaves a restarted Vault
  sealed. The fix is `scripts/seed-vault-kms.sh --update-ip`.
- **The first restart after the migration logs one `value has no key-id in common` warning.**
  It is the seal generation moving to 1. A second restart does not log it.
- **Unseal over the HTTP API, never `vault operator unseal`**, for a recovery path that needs
  one. That command takes a positional `[KEY]` and has no stdin convention, so piping to it
  passes the literal `-` and fails with an error that reads like a bad key.

### History: the nightly seal and the two watchers (PET-373)

- **223 restarts nightly, so Vault seals nightly.** pve03's `vzdump` job runs at 02:45
  in `mode: stop`, so every guest on the node stops and starts. Vault comes back sealed
  and 223 boots around 02:48. That mode is correct and is not a bug to fix: pve03's
  guests sit on a plain directory store, where `mode: snapshot` degrades to a
  file-by-file rsync that never finishes, and `suspend` runs the same first pass. The
  measurements are in `ansible/roles/backup-store/tasks/jobs.yml`. Treat the nightly
  seal as permanent until pve03 gets snapshot-capable storage.

- **Two things unseal it, and that redundancy is deliberate.** `vault-unseal.timer` on
  pete-pi-1 is the primary, because the pi is always on. The launchd agent
  `dev.pdlab.vault-unseal` on the Mac stays installed as the fallback for when the pi
  is down or being rebuilt. They race every five minutes; the race is harmless, because
  whichever arrives first opens Vault and the other takes its early exit. **Do not
  remove the Mac agent** on the grounds that the pi covers it — that removes the only
  path that works when the pi does not.

- **The Mac alone was never enough.** launchd does not fire `StartInterval` jobs while
  the machine sleeps; it coalesces them into one run on wake. On 2026-09-09 the Mac
  slept on battery and Vault stayed sealed from 02:48 to 12:22, failing the nightly
  `infra-reconcile`. The two nights before, the same agent unsealed within two minutes.
  A watcher that depends on a laptop being awake works until the night it does not.

- **Unseal over the HTTP API, never `vault operator unseal`.** That command takes a
  positional `[KEY]` and has no stdin convention, so piping to it passes the literal
  `-` and Vault rejects it with a message about a bad hex or base64 string — which
  reads like a corrupt key and sends you off measuring byte lengths. `PUT /v1/sys/unseal`
  with the key in the request body also keeps it out of `ps` and out of shell history.

- **A sealed Vault already reads as DOWN in Uptime Kuma**, because the `vault` monitor
  accepts only 2xx and `/v1/sys/health` answers 503 when sealed. What Kuma cannot see is
  the *watcher* failing while Vault happens to be open, so the daily digest reports the
  timer's state and its last log line.

## Vault — TLS + GitHub-OIDC (PET-29)

- **Self-signed CA, so verify — don't skip.** Vault on .223 serves an HTTPS listener
  with a self-signed CA (matches the LAN's insecure Proxmox/MinIO posture). The CA is
  committed at `environments/homelab/vault-ca.crt`. Verify against it
  (`VAULT_CACERT=…/vault-ca.crt` locally; vault-action's `caCertificate` in CI) — never
  `tlsSkipVerify`/`-tls-skip-verify`. A leaf-cert SAN must cover the address you dial
  (this cert lists `192.168.50.223` + `vault.local`); dialing a name not in the SAN
  fails TLS even with the right CA.

- **`vault-action`'s `caCertificate` wants BASE64-encoded PEM, not raw PEM or a path.**
  A workflow `with:` value can't read a file, so add a preceding step that base64s the
  committed CA into a step output and pass that:
  `echo "b64=$(base64 -w0 vault-ca.crt)" >> "$GITHUB_OUTPUT"` →
  `caCertificate: ${{ steps.<id>.outputs.b64 }}`. The path is relative to the job's
  `working-directory` (CI `cd`s into `environments/homelab`, where the cert lives).

- **GitHub OIDC `sub` differs by event.** push-to-main →
  `repo:<owner>/<repo>:ref:refs/heads/main`; pull_request →
  `repo:<owner>/<repo>:pull_request`. Bind exactly the events that legitimately mint a
  token — never repository-only (any branch/workflow). **For `petedio-iac` the
  `github-actions` role is now MAIN-PUSH ONLY (PET-104):** the PR job moved to a
  GitHub-hosted, no-Vault `fmt`/`validate` (PR-controlled code must not run on the
  self-hosted LAN runner or mint creds), so no `pull_request` run mints credentials. The PET-866 plan comment runs from `workflow_run` under its own role (`deploy-terraform-plan`), so do
  NOT re-add the `pull_request` sub here. The two-sub "bind BOTH" pattern still applies to
  roles whose repo genuinely runs a credentialed PR job (e.g. `media-ci`, `colatro-ci`
  until they get the same PET-104 treatment).

- **A `sub` names a branch, not a workflow or an event (PET-675).** A `workflow_dispatch`
  or a `schedule` on `main` sends the same `sub` as a push to `main`, so a role bound to
  `sub` alone can be minted by any workflow on `main`. That holds only while every workflow
  on `main` runs reviewed code. A dispatched job that checks out a PR head runs branch code
  under that `sub`. So a role that holds homelab credentials binds `repository`, `ref`,
  `event_name` and the workflow file: `workflow_ref` for a top-level workflow, and
  `job_workflow_ref` for a reusable one, whose `workflow_ref` names its caller.
  `github-actions`, `media-updates` and `claude-247-deploy` follow it. (`openfaas-ci` followed it until PET-888 removed it.)

- **The Terraform provider only takes STRING `bound_claims`, not lists.** Put multiple
  allowed values in ONE comma-separated string with OR semantics:
  `bound_claims = { sub = "<main-sub>,<pr-sub>" }`, and set
  `bound_claims_type = "string"` (exact match) — `glob` is only for wildcards.

- **`jwtGithubAudience` MUST equal the role's `bound_audiences`.** We use
  `https://github.com/PeteDio-Labs` (`var.github_oidc_audience`). A mismatch → Vault
  rejects the login with an audience error, not an obvious one.

- **Public repo + self-hosted runner = a real exposure (follow-up).** Fork
  `pull_request`s can run on a self-hosted runner that can reach Vault. The `sub`
  binding scopes WHICH OIDC tokens are accepted, but doesn't stop untrusted PR code
  from running on the runner. Gate fork PRs (require-approval / trusted-only) before
  relying on this in anger.

- **`terraform validate` still needs `VAULT_ADDR` set** even though it never connects.
  The `vault` provider's `address` is a required argument; with no `VAULT_ADDR` in the
  env, `validate` fails with `Missing required argument … "address"` (not a connection
  error). CI pins it in the job `env:`; locally export it before `validate`/`plan`.

- **CI→Vault cutover is lockout-guarded (PET-29).** vault-action's `$GITHUB_ENV` exports
  OVERRIDE job-level `env` defaults, so the static repo secrets and the Vault path
  co-exist harmlessly (statics are dead weight once Vault works). Delete the static
  fallback secrets ONLY after a Vault-only apply is green on `main` — never in the same
  change that removes their last reference.

## Vault provider v5 — ephemeral reads + write-only (PET-190 / PET-107)

- **v5 needs Terraform ≥ 1.11 and `data` on `vault_kv_secret_v2` is deprecated.** The 4→5
  bump multiplexes the provider onto the Plugin Framework; `required_version` must be
  `>= 1.11` (the floor for ephemeral resources + `*_wo` args). Read a secret with
  `ephemeral "vault_kv_secret_v2"` instead of `data "..."` — its `.data` is the **same
  `map(string)`**, so only the keyword and lifecycle change; the `try(...data["key"])`
  access pattern carries over verbatim. `skip_child_token` and the `VAULT_ADDR`/`VAULT_TOKEN`
  env config are unchanged in v5 (v5 only stops *prompting* for address/token — it still
  errors if neither env nor config sets them, so the "validate needs VAULT_ADDR" rule holds).

- **Ephemeral values are context-restricted — that's the whole point, and it bites.** A
  value that references an ephemeral resource (directly or via a `local`) is itself
  ephemeral and may ONLY flow into: a **provider config** argument, a **write-only** (`*_wo`)
  resource argument, an `ephemeral = true` variable/output, or another ephemeral resource.
  Put it in a normal resource arg or a plain `output` and `terraform validate` hard-errors.
  Consequences for this repo: (a) the Postgres role password goes through
  `module owner_password` (declared `ephemeral = true`) into `postgresql_role.password_wo`,
  NOT `password` (the two are mutually exclusive); (b) the Cloudflare `api_token` (ephemeral)
  feeds only `provider "cloudflare" { api_token }`, while the **non-secret** account/zone/tunnel
  IDs had to MOVE OUT of the KV read to plain `TF_VAR`s — a KV v2 read is all-or-nothing, so
  keeping a `data` source just for the IDs would re-leak the token into state, and the IDs feed
  a data-source arg + outputs (non-ephemeral contexts) so they can't ride the ephemeral read.

- **Write-only passwords are diff-invisible → `password_wo_version` is the rotation lever.**
  `postgresql_role.password_wo` (cyrilgdn/postgresql ≥ 1.26) is never in the plan, so changing
  the Vault value alone does NOT trigger a re-apply. Bump the paired
  `password_wo_version` (here `var.poker_db_password_version` / `var.admin_db_password_version`)
  to push a rotated password through. This is a behaviour change from the v4 data-source model,
  where a rotated Vault value flowed through automatically on the next apply.

- **`terraform init -upgrade` collapses the lockfile to the LOCAL platform only.** Running
  it on macOS rewrote each provider's hashes down to `darwin_arm64`, dropping the
  `linux_amd64` entry the self-hosted runner needs — a green local validate that would fail
  `init` on the CI runner. After an upgrade, restore multi-platform coverage with
  `terraform providers lock -platform=linux_amd64 -platform=darwin_amd64 -platform=darwin_arm64`
  in every root whose lock changed (registry-only, no LAN/Vault). Verify ≥1 `h1:` per provider
  per platform before committing.

## App rollout — Co-latro / poker-api 230 (PET-12/43/44) — history: torn down 2026-09-08 (PET-366)

- **The `ansible` Vault policy can't read `kv/poker/*` — by design.** Least-privilege:
  Ansible host-config reads `kv/iac/*` + `kv/services/*`; the app DB creds (`kv/poker/db`)
  are read by the `terraform`/`ci-read` policies. So the poker-api rollout resolves
  `DATABASE_URL` with the **`terraform-local` AppRole** in its wrapper
  (`scripts/deploy-poker-api.sh`), NOT an in-playbook `ansible`-policy lookup. Don't widen
  the `ansible` policy to "fix" a permission-denied here — use the right token.

- **The poker-api rollout's secrets span TWO policies → log in TWICE.** `kv/poker/db` is
  readable only by `terraform`/`ci-read`; `kv/services/{registry,minio-frontend}` (there is no `kv/services/nexus` — that guess shipped a broken deploy in PET-99) only by
  `ansible`. **No single token reads both.** `deploy-poker-api.sh` logs in with each AppRole
  for its own domain. When the rollout moves to the runner (OIDC CD-on-merge), the **`ci-read`**
  policy reads `kv/poker/*` but **not `kv/services/*`** — grant it `kv/data/services/nexus` +
  `kv/data/services/minio-frontend` (or relocate those creds) before the runner can deploy.

- **`kv/iac/minio` is scoped to the `tfstate` bucket ONLY** (see `reseed-minio-vault.sh`
  policy JSON). It cannot read app buckets like `co-latro-frontend`. Mint a separate
  bucket-scoped svcacct (`scripts/reseed-minio-frontend-vault.sh` → `kv/services/minio-frontend`)
  rather than reusing the tfstate credential.

- **nginx `default_server` clash.** A `listen 80 default_server` site (the co-latro frontend)
  collides with the distro's stock default site — `nginx -t` fails with a duplicate
  default_server error. Remove `/etc/nginx/sites-enabled/default` before reload, and always
  gate the reload behind `nginx -t` so a bad config can't take nginx down.

- **`mc mirror --remove` deletes web-root files absent from the bucket.** Intended (the web
  root mirrors the `co-latro-frontend` bucket = source of truth) — just don't hand-edit files
  under `/var/www/co-latro`; they'll be wiped on the next sync.

- **Backend `/health` is at the ROOT, not under `/api`.** nginx proxies only `/api/` → `:3020`,
  so `/health` is NOT reachable through nginx (the SPA fallback serves index.html for it). Health
  checks must hit `http://127.0.0.1:3020/health` directly on the box; smoke-test nginx with a real
  `/api/...` route instead.

## OpenFaaS / faasd (PET-86)

- **Creating an LXC NIC needs `SDN.Use` on the bridge's SDN zone** (newer Proxmox). The IaC
  token 403s on create: `Permission check failed (/sdn/zones/localnetwork/vmbr1, SDN.Use)`.
  LXCs 230/231/232 predate this enforcement. Fix once, out-of-band (root@pam on the node):
  `pveum role add IaCSDNUser -privs "SDN.Use,SDN.Audit"` then
  `pveum acl modify /sdn/zones/localnetwork -roles IaCSDNUser -tokens 'petedio@pam!iac' -users 'petedio@pam'`.

- **faasd in an unprivileged LXC needs `/dev/net/tun`** for its CNI bridge. Without it the
  gateway/functions deploy but get no network (invokes hang / "no route to host"). Pass it
  through on the node: `pct set <id> -dev0 /dev/net/tun,mode=0666` + reboot (the line is in
  `playbooks/proxmox/configure-lxc-features.yml`, PET-378). nesting+keyctl are necessary but NOT sufficient for faasd.

- **faasd basic-auth secret files must be `0644`, not `0600`.** The gateway runs as a NON-root
  user and bind-mounts `/var/lib/faasd/secrets/basic-auth-{user,password}` → `/run/secrets`.
  With `0600 root:root` it can't read them and **silently exits** — and since the gateway is the
  ONLY core service that reads basic-auth, only it dies (nats/prometheus/queue-worker stay up),
  masquerading as a CNI "no route to host" on `:8080`. faasd's own generated secrets are `0644`.

- **Don't PUSH a custom gateway password — let faasd own it and CAPTURE it.** Overwriting
  basic-auth-password from Vault + restarting faasd proved unreliable: the gateway returned 401
  to its *own* on-disk password (confirmed via raw `curl`, so not a faas-cli quirk) even after a
  full container recreate — worst on gateway **0.27.12**. Working model: let `faasd install`
  generate the password (gateway image must be **>= 0.27.13**), then read
  `/var/lib/faasd/secrets/basic-auth-password` and seed it into Vault. See
  `ansible/playbooks/configure-openfaas.yml` (capture model) + `scripts/deploy-openfaas.sh`.

- **`faasd install` must run from the faasd source-clone dir.** It reads `./hack/*.service`
  templates relative to CWD; run elsewhere and it errors *after* truncating
  `/var/lib/faasd/docker-compose.yaml` to 0 bytes → `faasd up` then fails with
  "Top-level object must be a mapping" and crash-loops. Recover by restoring the compose from
  the clone: `cp /opt/faasd-src/docker-compose.yaml /var/lib/faasd/`.

- **Private-registry pulls (Zot on registry-106 — down since 2026-09-03 with no blob store left, PET-389): creds go in `/var/lib/faasd/.docker/config.json`** (PET-88),
  standard Docker format `{"auths":{"docker.pdlab.dev":{"auth":"<base64 user:pass>"}}}` — NOT
  `~/.docker/...` and NOT a faasd CLI flag. `docker.pdlab.dev` is publicly-trusted, so (like Docker
  on 230) **no CA install / insecure-registries** is needed — only the auth. Written `0600` by
  `configure-openfaas.yml`; restart **`faasd-provider`** (the puller) to pick up a change. Don't
  create it with `docker login` on macOS — the helper leaves an empty `auth` (templating it is why
  the play builds the base64 itself).

## agent-loop host (242) — toolchain (PET-125/131/139/140) — history: fleet retired 2026-07-21, host destroyed 2026-08-24 (PET-307)

- **npm globals for the loop must live in a USER-writable prefix, not `/usr`.** The loop
  runs as non-root `agent` (no sudo). Installing Claude Code / Bun as root into the system
  npm prefix (`/usr/lib/node_modules`) makes the agent's `npm -g` writes — including Claude
  Code's **auto-update** — fail with `Auto-update failed: no write permission to npm prefix
  · Run /doctor` (EACCES). Fix (PET-139): set the agent's npm prefix to `~/.npm-global`
  (role var `agent_loop_npm_prefix`, written to `~/.npmrc`), install both globals **as the
  `agent` user** into it, and put `~/.npm-global/bin` on PATH ahead of `/usr/bin` so the
  user-owned, self-updatable copy wins. Don't `chown -R` the system prefix or give the
  agent sudo — give it its own prefix. **Migration note:** a host first built by the old
  role still has the root-global copy in `/usr`; the new role leaves it **shadowed** (PATH
  prefers the agent copy) rather than removing it — reaping `/usr`'s copy live would break
  the running loop's tmux shell (cached `claude` path + a PATH set before the `.bashrc`
  edit). Remove it by hand (`npm rm -g …` as root) only while the loop is idle. A
  long-running `claude` keeps showing the warning until it's **restarted in a fresh shell**.

- **`community.general.pipx` needs pipx ≥1.7.0 — Ubuntu 24.04 apt ships 1.4.3.** Every pipx
  task fails `The pipx tool must be at least at version 1.7.0` if you rely on the apt
  package, so the loop's verify tooling (ansible-core / yamllint / ansible-lint) never
  installs. Install pipx via **pip** instead (`--break-system-packages`, since 24.04's
  python is PEP-668 externally-managed; system pip lands it in `/usr/local/bin`, ahead of
  `/usr/bin`) and reap the stale apt pipx. PET-140.

- **Vault Agent `remove_secret_id_file_after_reading` defaults to TRUE.** The loop reads its
  own secrets via a Vault Agent that auto-auths with the read-only `agent-loop` AppRole and
  sinks a renewing token to `~agent/.vault-token` — so `scripts/proxmox-ro-config.sh`'s Vault
  fallback works with no env var and no claude restart (the CLI reads the token off disk).
  But the Agent **deletes the `secret_id` file after first use** unless you set
  `remove_secret_id_file_after_reading = false`; without it an Agent restart (or Ansible
  re-run that re-templates the config) can't re-auth and the token sink goes stale. The host
  needs the `vault` binary too (the CLI/`vault agent` are one binary) — the helper's Vault
  fallback was dead weight until this. PET-141.

## Cloudflare — tunnel ingress + Access (PET-35/187/38)

- **v5 `cloudflare_zero_trust_access_application.policies` is a list of OBJECTS, not IDs.**
  `policies = [cloudflare_zero_trust_access_policy.route[k].id]` PASSES `terraform validate` (a
  `for_each` resource id is unknown at validate time, so element typing is skipped) but **fails
  the apply plan** with `Inappropriate value for attribute "policies": element 0: object
  required, but have string` — the classic validate-green / apply-red trap, and it only surfaces
  on the apply-on-merge runner. Use the object form:
  `policies = [{ id = cloudflare_zero_trust_access_policy.route[k].id }]`. (`modules/cloudflare-ingress`.)

- **Access policy `include` is v5 attribute syntax**, not v4 blocks:
  `include = [{ email = { email = "x@y" } }]` / `[{ email_domain = { domain = "y" } }]` /
  `[{ everyone = {} }]`. The v4 `include { email = [...] }` block form fails validate on `~> 5`.

- **Fail-closed an Access-gated route.** A public CNAME must not be created before its Access
  app, or a missing token scope / Zero-Trust-org error mid-apply leaves the hostname routed but
  **ungated**. `cloudflare_dns_record.route` carries
  `depends_on = [cloudflare_zero_trust_access_application.route]` so a failed Access create leaves
  no resolvable hostname. Relatedly, the CF API token (`kv/iac/cloudflare`, the
  `homelab-tunnel-management` token) needs **Account · Access: Apps and Policies · Edit** on top
  of Tunnel + DNS — and the apply only fails on a missing Access scope AFTER merge.

- **Authentik OIDC as a Cloudflare Access login method** (PET-38) has two traps: (1) the
  Authentik provider's **authorization flow must be implicit-consent** — explicit-consent
  silently breaks CF's machine redirect; (2) **endpoint path asymmetry** — `authorize`/`token`
  are GLOBAL (`https://auth.pdlab.dev/application/o/...`) but `jwks`/`.well-known` are
  **per-slug** (`.../application/o/<app-slug>/...`); wrong slug placement = login fails. CF's
  callback is `https://<team>.cloudflareaccess.com/cdn-cgi/access/callback`. The runbook that
  held the full procedure went with the fleet on 2026-07-21; `scripts/reseed-authentik-oidc-vault.sh`
  re-seeds the app's OIDC secret.

## Terraform — a local plan/apply is NOT the same plan CI runs

- **`terraform apply` from a laptop, with no extra env, plans to DESTROY the resource pool and
  every one of its memberships.** `var.manage_resource_pool` defaults to **false** (PET-160,
  after the PET-159 poison-pill incident), while CI sets `TF_VAR_manage_resource_pool` from the
  repo variable `MANAGE_RESOURCE_POOL`, which is **true**. So the pool exists in state, and any
  local run without the variable sees `count = 0` and proposes removing it. Nothing warns you;
  it just appears in the plan as destroys alongside whatever you were actually changing.

  **The count grows with the lab** — it was 7 memberships (8 destroys) when this was written and
  is 13 (14 destroys) once PET-355 added media-dash-237 and backfilled plane-235. Do not
  pattern-match on the number; match on the resource type, `proxmox_pool_membership.lxc[*]`
  plus `proxmox_virtual_environment_pool.homelab[0]`.

  **There is a second variable, and it hides** because it produces a quiet
  `1 to change` rather than a destroy: `TF_VAR_postgres_db_password_versions`, from the repo
  variable `POSTGRES_DB_PASSWORD_VERSIONS` (today `{"plane":2}`). Without it the plan proposes
  `password_wo_version = "2" -> "1"` on `module.postgres_db["plane"].postgresql_role.owner`,
  which is an unrequested password rotation on the tracker's database.

  Export both before any local plan. Read them off the repo rather than trusting this file,
  since both are repo variables and can change without a commit here:

  ```bash
  gh variable list --repo PeteDio-Labs/petedio-iac
  ```

  Treat **any** destroy in a plan whose change was additive as a STOP: check whether it belongs
  to a gate you didn't set rather than to your edit.

  This surfaced twice. First during the databases.tf consolidation, where the real change was
  `2 to import, 1 to add, 1 to change, 0 to destroy`. Then again in PET-355, where adding one
  container planned as `1 to add, 1 to change, 12 to destroy` locally and `1 to add, 0 to
  change, 0 to destroy` once both variables were set. Both times every extra line was
  pre-existing drift between the local and CI variable sets, and nothing to do with the edit.

- **Adding a Postgres database now touches one file** (`environments/homelab/databases.tf` —
  one entry in `local.postgres_databases`), but its secret must be readable by **ci-read**
  before the merge that adds it. That grant lives in the `vault-config` root, which is
  operator-applied via `scripts/apply-vault-config.sh` and **never runs in CI** — so it does not
  land with a normal merge, and apply-on-merge fails on a permission denied it cannot diagnose
  for itself.

## Declare it, don't run it: Terraform blocks before scripts

When a repair can be expressed as config, express it as config. A `.tf` change is reviewed,
gated by the plan, applied on merge and re-applied for free. A script is none of those, and it
can run at the wrong moment or not at all.

Check before assuming Terraform cannot say it. The answer is usually yes:

- An `import` block replaces `terraform import`.
- A `removed` block replaces `terraform state rm`.
- A `moved` block replaces a rename-shaped `terraform state mv`.
- `ignore_changes` and `-replace` cover most of the rest.

Two limits are real, found so far:

- `removed` addresses a resource, never one instance of a `for_each`.
- `removed` cannot be paired with `import` to repoint an address the config still declares.

Write a script only for what the language cannot say, and record the refusal verbatim in the
script. A script that survives that test must be idempotent, guarded against running out of
order, and back up whatever it rewrites.

The same rule applies to hosts: Ansible over SSH-and-remember. The known exceptions are the
`root@pam`-gated ones (`features`, bind mounts, device passthrough), covered under
"Proxmox / bpg" above.

Moved here from the workspace `CLAUDE.md` on 2026-09-14 (PET-435). That file pointed at this
one for the syntax while the text lived only in `CLAUDE.md`.

## Claude Code as a service — the Claude host (247) (PET-396)

- **Remote Control and the Chrome integration both refuse API keys and long-lived
  `claude setup-token` tokens.** Each needs an interactive claude.ai login on a Pro, Max,
  Team or Enterprise plan. That removes the unattended provisioning path entirely: a play
  can install Claude Code, render its units and set every variable, and the host still
  cannot serve until a human runs `/login` over SSH. Plan the rollout as two phases and
  leave the units **stopped** in phase one — a server started without an eligible login
  exits immediately, and an unbounded `Restart=always` turns a missing step into a crash
  loop that reads like a broken host. Bound it with `StartLimitIntervalSec` +
  `StartLimitBurst` in `[Unit]` so it lands in `failed` instead, and remember that clearing
  `failed` needs `systemctl reset-failed` before the next start will be accepted.

- **A `claude remote-control` unit started before the one-time consent waits at the prompt
  forever, and every surface calls it healthy (PET-431).** The server asks
  `Enable Remote Control? (y/n)` until `remoteDialogSeen` is true in `~/.claude.json`. Under
  systemd stdin is `/dev/null`, so nothing answers. The process stays `active`, holds no
  connection, and logs only the feature's introduction — *"The session keeps running on this
  machine…"* — which reads like a ready banner and means the opposite. `lab-verify` passed on
  that sentence from PET-406 until PET-431. Only running `claude remote-control` by hand and
  answering `y` records the consent; Remote Control used from an interactive `claude` session
  served on 247 for two days and never wrote the key. The role checks for it before starting
  a unit, and the playbook fails the run while it is missing.

- **A `claude remote-control` unit in a directory nobody has trusted exits at once and lands
  in `failed`, the opposite of the consent above (PET-499).** The two look alike from the
  docs: each is a hand step over SSH that a unit cannot take. They behave in opposite ways.
  The consent waits at its prompt and systemd reports the unit `active`. An untrusted
  directory makes the server log ``Error: Workspace not trusted. Please run `claude` in <dir>
  first…`` and exit 1. `Restart=always` retries every 30 s, the fifth start in 5 minutes trips
  `StartLimitBurst`, and systemd parks the unit in `failed`. Accepting the dialog later does
  not restart it: run `systemctl reset-failed` and then start it, or re-run the deploy script.
  Four places on `main` said an untrusted unit waited at the prompt like the consent, until
  PET-499 corrected them.
  - **`activating` is not a slow start.** Between retries the unit sits in
    `activating (auto-restart)`, so `systemctl is-active` prints `activating` and reads like a
    server still coming up. That misled PET-498. Read `NRestarts` from `systemctl show`, or
    the journal, instead.
  - **The key is `projects["<dir>"].hasTrustDialogAccepted` in `~/.claude.json`.** Claude Code
    2.1.280 looks it up from the working directory up to the repository root, so for a unit
    whose directory is a repository root, only that directory's entry counts. The role reads
    it per unit, as the session user, and starts only the trusted ones. The playbook fails the
    run naming each untrusted directory. Do not seed the key from the play: the dialog is where
    a person reads what the directory can run before a session trusts it.

- **A host that serves Remote Control must declare `claude_remote_enable: true`, never pass
  it with `-e` (PET-431).** The role's `false` stops and disables the units. The bootstrap
  once passed `-e claude_remote_enable=true` a single time, so the next run without the flag
  — `deploy-claude-loop.sh`, renamed `deploy-claude-247.sh` in PET-493, on 2026-09-12 —
  stopped claude-247's server with nobody asking
  it to. `inventory/host_vars/claude-247.yml` holds the declaration.

- **`SendMessage` delivers only within one permission-mode class, and reports `success`
  either way (PET-431, PET-433).** With `crossSessionInbound` unset, Claude Code 2.1.270
  auto-delivers a message only bypass↔bypass or prompting↔prompting, and holds any other in
  the receiver's transcript for approval. A `bypassPermissions` session on 247 and the
  prompting Mac session held each other's messages until 247's session moved to `auto`, and
  every send in between reported `success`. That is why the unit starts sessions in `auto`.
  Count a message as delivered only when its reply arrives. Setting
  `crossSessionInbound: accept` on a bypass session instead would let a prompting session
  steer it without approval.

- **`-e var=false` is a truthy STRING, so an enable gate needs `| bool` on every read.**
  Ansible's `-e key=value` never yields a bool. `{{ 'started' if enable else 'stopped' }}`
  evaluates to `started` under `-e enable=false`, while a sibling `enabled: "{{ enable }}"`
  goes through Ansible's own coercion and says false — leaving a **running, disabled** unit.
  Worse, a `when: not enable | bool` elsewhere in the play *does* coerce, so the closing
  message cheerfully reports the units as stopped. Found in review of PET-396; it is the
  green-check-over-work-that-never-happened shape in miniature, inside one play.

- **`bypassPermissions` is refused as root and under `sudo` on Linux.** A unit that runs
  the server as root fails at startup, so the dedicated non-root user is a requirement of
  the mode, not hygiene. The check is skipped inside a recognized sandbox, which an LXC is
  not.

- **Flags go AFTER the `remote-control` subcommand.** A global `claude` flag placed before
  it is not carried over to the sessions the server creates, and Claude Code refuses to
  start rather than run them with less than you asked for, naming the flag to move. So
  `claude remote-control --permission-mode X` works and `claude --permission-mode X
  remote-control` does not — which looks like the same command to anyone tidying a unit file.

- **Four telemetry opt-outs disable Remote Control, and it does not present as a setting.**
  `DISABLE_TELEMETRY`, `DO_NOT_TRACK`, `CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC` and
  `DISABLE_GROWTHBOOK` each disable the feature-flag evaluation the feature's availability
  depends on, wherever they are set — shell, unit, or a `settings.json` `env` block. The
  symptom is "unavailable", which reads like an outage rather than something you chose.

- **The startup trust dialog never saves trust for a home directory.** Start the first
  session from a project directory, or Remote Control refuses to run later for a reason
  that points nowhere near the trust prompt you clicked past weeks ago.

- **`claude -p` skips the trust dialog entirely, so trust is not a constraint on an
  unattended job** (`claude --help`, under `-p`: the dialog is skipped whenever Claude runs
  non-interactively, which includes any run whose stdout is not a TTY). Read that both
  ways. It means the PET-399 work loop can run in a directory nobody ever trusted by hand,
  which is what lets it keep its own clone instead of sharing the one a human drives. It
  also means a piped `claude` in a directory you did not mean to trust does not stop to
  ask. Trust does not gate the claude.ai connectors either: the loop's clone on 247 has no
  trust recorded, and a `claude -p` there still loaded all seven (PET-487, 2026-09-21). Its
  `init` message lists them as `pending` with zero `mcp__` tools, because they are still
  connecting. Do not read that as "no MCP tools".

- **`--max-turns` works in Claude Code 2.1.270, although `claude --help` does not list it
  (PET-435).** This bullet used to say the flag did not exist, from reading `--help` alone.
  Measured on 247 on 2026-09-14: `--max-turns 1` gave `subtype=error_max_turns`,
  `is_error=true`, `num_turns=2`; the same prompt without it succeeded in 3 turns; an
  unknown flag fails with `error: unknown option`. In text output a stop prints `Error:
  Reached max turns (N)` and exits 1. The loop passes `--max-turns` and keeps `timeout`
  around the process, with a `TimeoutStartSec` above it in the unit, so the inner bound
  reports first and says why. **Test a flag, don't infer its absence from `--help`.**

- **Four switches decide which MCP servers a `claude -p` session loads, and the environment
  variable loses to a file the session can write (PET-487).** Measured on 247 on 2026-09-21
  with Claude Code 2.1.270, as the loop user, in its clone:
  - `ENABLE_CLAUDEAI_MCP_SERVERS=false` in the process environment turns the claude.ai
    connectors off. An `env` block in `~/.claude/settings.json` that sets it to `"true"`
    beats the process environment, and all seven connectors come back.
  - `--settings '{"env":{"ENABLE_CLAUDEAI_MCP_SERVERS":"false"}}'` beats user settings. It
    held against that hostile file, for `mcp list` and for a session.
  - `--strict-mcp-config` with no `--mcp-config` loads zero MCP servers and zero `mcp__`
    tools, against the hostile file too.
  - `claude mcp list` ignores `--strict-mcp-config`: with it, the list still named all seven.
    It does follow the environment and `--settings`. It connects to every server it lists to
    check its health, so treat it as starting them.
  - `--mcp-config` is variadic and takes every argument after it. Placed before `mcp list`,
    it read `mcp` and `list` as config files and failed with `MCP config file not found`.

  The loop passes the first three to the session and proves the result with `mcp list`
  before every session. Keep the switch out of `~/.claude/settings.json`, which a session can
  rewrite, and out of managed settings, which would also strip the connectors from the
  Remote Control sessions on the host.

- **This host needs `nesting=1` for systemd, and no `keyctl`, because nothing here runs
  Docker.** Debian 13 ships systemd 257, which fails `tmp.mount`, `dev-mqueue.mount` and
  `run-lock.mount` without nesting. `playbooks/proxmox/configure-lxc-features.yml` declares 247 as
  nesting only and converges it, and the flag takes effect after a `pct reboot 247`
  (PET-557). There is still no `scripts/lxc-features-<id>.sh` step. Keep `keyctl` off: the
  day something here wants Docker is the day this host gains a second feature to remember.

- **Remote Control opens no inbound port.** The session registers with the Anthropic API
  over outbound HTTPS and polls it, so the most remotely-reachable box in the lab needs no
  Cloudflare route, no UFW rule and no port forward. The corollary is that liveness cannot
  be checked by connecting to it: `lab-verify` asserts an established outbound :443
  connection instead, because an `active` unit with an expired login looks identical to a
  working one.

  ⚠ PET-406 replaced that assertion with a journal "ready banner", after measuring zero TCP
  sockets on the unit while Remote Control demonstrably worked. The unit was waiting at its
  consent prompt, and a hand-started `claude` was doing the serving with 26 connections of its
  own. A serving unit, measured on 2026-09-14, held 18 or 19 established :443 connections in
  its first minute and a steady 3 or 4 after (minimum 3 over 30 samples), all owned by
  `claude.exe` in the unit's cgroup. PET-431 restored the assertion. Keep attributing the
  sockets to the unit's cgroup, or the hand-started process passes the check for it.

- **A starting `claude remote-control` redraws its status line into the journal in a burst,
  then goes quiet.** On 2026-09-14 a start logged about 670 lines in its first 2.5 minutes,
  then logged only reconnects, and 0 lines in a quiet two-minute window. A tail taken during
  the burst shows only redraws, and a rate measured then is not a rate: extrapolated from the
  burst, it read as 400,000 lines a day, and it went into three documents before a
  steady-state measurement caught it (PET-431). Read the first lines of the current start
  (`_SYSTEMD_INVOCATION_ID=`, then `head`), where the connect, consent and login lines are.

- **Debian's `.bashrc` returns early for non-interactive shells, so a PATH line appended
  there is invisible to `su - user -c ...` and to systemd.** Not Claude-specific, but it is
  exactly the trap that makes a health check report a working host as broken: set `PATH`
  explicitly in the unit, and use absolute paths in checks.

- **Chrome integration cannot be satisfied by a browser on the node.** It pairs over native
  messaging — a local pipe keyed to a file in the session user's own home — so Claude Code
  and the browser must be the same user on the same machine, and headless is unsupported
  (browser actions run in a visible window). A browser on the hypervisor next to a Claude
  Code LXC pairs with nothing. Evaluated and dropped for 247; if it is ever wanted, it costs
  a desktop and a remote-desktop transport **inside** the container.

## `ansible-lint <dir>` can examine nothing and call it a pass (PET-397)

- **`ansible-lint .` run inside `ansible/` reports `Passed: 0 failure(s), 0 warning(s) in 0
  files processed of 1 encountered` and exits 0.** It is not linting the tree; it is linting
  nothing and saying so in a line nobody reads. Pass explicit targets — `ansible-lint roles/
  playbooks/` processes the whole tree — and assert the processed count in CI.

- **Zero is the wrong threshold for that assertion.** Once a `.ansible-lint` config exists in
  the directory, the same collapsed invocation reports `1 files processed`, still green. A
  guard written as `-eq 0` passes it. Floor the count against something that grows with the
  repo instead: `.github/workflows/ansible-validate.yml` uses roles + playbooks, counted in
  an earlier step that itself refuses to continue on zero.

- **`syntax-check[unknown-module]` usually means a missing collection, not a typo.** Nine of
  them appear across this repo until `ansible-galaxy collection install -r
  requirements.yml` has run from `ansible/`. They are deliberately NOT suppressed with `# noqa`, so a
  silently failed collection install turns the check red rather than skipping those files.

- **There is no ignore file — suppress at the site, with the reason.** The tree lints clean
  at the `production` profile. Eleven findings were deliberate and carry `# noqa: <rule>`
  where the code is, with the why above them. Three of those are worth knowing before you
  "tidy" one: `apt-get -s upgrade` in `apt-hygiene` is a SIMULATION whose stdout is parsed —
  the `ansible.builtin.apt` form would actually upgrade ~190 packages on pve03;
  `systemctl start --wait` in `vault-unseal` propagates the oneshot's exit code, which
  `systemd_service: state=started` discards; and the reboot in `ollama-service` must precede
  the `nvidia-smi` assert in the same play, so it cannot become a handler.

- **`set -o pipefail` needs `executable: /bin/bash`.** `/bin/sh` is dash on Debian and
  answers `Illegal option -o pipefail` with rc=2. Fixed once on runner-233 (`6cb5bfb`), and
  again in `configure-openfaas.yml` when the lint backlog was cleared. If you add a pipeline
  to a `shell:` task, add the `args: executable:` in the same edit.

- **Renaming a handler breaks every `notify:` that names it.** PET-303 did exactly that and
  left a dangling notify. When `name[casing]` makes you capitalise a handler, grep the repo
  for the old string and move the notifies in the same commit — `Restart zot` alone has four.

## A sudoers grant belongs to the UID, not to the process you wrote it for (PET-408)

> **History.** `PET-547` retired the PET-399 work loop on 2026-09-30, and
> `roles/claude-code/tasks/loop-retired.yml` removes its files. The rule applies to any
> program that starts a session.

- **If a program runs a `claude -p` session as its own user, that session inherits every
  sudo grant the program has.** The PET-399 loop shipped with `/etc/sudoers.d/claude-loop`
  granting `claude` two exact broker commands, no wildcards, `visudo`-validated — a
  textbook-narrow grant. It was still wrong, because the tick ran as `claude` and started a
  session as `claude`, and the session's instructions come from a Plane work item. Anyone
  who could write one could run the granted command directly and skip every guard in the
  tick. Narrowing *which* commands a grant covers does nothing about *who* can call them.

- **Invert the privilege instead of reaching up through it.** The unit now runs as root,
  reads `/etc/claude-loop/` directly and calls `runuser -u claude` for the session and for
  every command that touches the working tree. `runuser` drops privilege and cannot raise
  it, so there is no grant to inherit and no sudo on the host at all.

- **`runuser` lives in `/usr/sbin`, which is not on a non-root `PATH`.** A tool check that
  demands it unconditionally fails a hand-run as the unprivileged user for a reason that has
  nothing to do with the problem. Require it only when `id -u` is 0, and set the unit's
  `PATH` explicitly — Debian's `.bashrc` returns early for non-interactive shells, so the
  role's `PATH` line never runs under systemd.

- **`HOME` does not follow `runuser -u`.** A root unit whose `Environment=HOME` points at
  `/root` makes `claude -p` look for the claude.ai login in the wrong place and report
  itself as not logged in. Set `HOME` to the session user's home in the unit.

- **A root process pushing from a user-owned clone must push to a URL, not to `origin`.**
  Pushing to a named remote updates that remote's tracking ref, which writes a root-owned
  file into a `claude`-owned `.git` and breaks the next session with objects it cannot
  touch. Pushing to an explicit URL updates no tracking ref, so root only reads the
  repository — and a session that repointed `origin` cannot redirect the push at all. Git
  also refuses a repository owned by another user, so the push needs
  `-c safe.directory=<path>`, scoped to that path and never `*`.

- **Removing a grant means removing the file, not deleting the template.** A host converged
  before the fix keeps `/etc/sudoers.d/claude-loop` forever if the role simply stops
  rendering it. Reconcile what you removed with `state: absent`, the same way the role
  already reaps undeclared `claude-remote-*` units.

## `git checkout <ref> -- .` restores files you deleted, through the index (PET-408)

- **It is a restore, not a merge.** It writes that ref's tree into the index *and* the
  working tree for every matching path. A file that exists at `<ref>` and was **deleted on
  your branch comes back already staged**, with no conflict and nothing in the output to say
  so. `git checkout HEAD -- .` afterwards does not undo it: that restores tracked files, it
  never removes an extra one. The next `git add -A` then sweeps it into a commit whose
  message describes something else entirely.

- **It happened here, on the branch whose purpose was the deletion.** Reading another
  branch's content to review it restored `roles/claude-code/templates/claude-loop-sudoers.j2`
  — the sudo grant PET-408 exists to remove — into a commit that claimed to add `follow:
  false` to two tasks. Nothing rendered the template, so no host would have received the
  grant; what would have shipped is a repository containing the thing PET-408 deletes, one
  task away from live.

- **Read another ref with `git show <ref>:<path>` or a separate worktree.** If you must use
  a pathspec checkout, name the paths rather than `-- .`, and run `git status --short` and
  `git diff --cached --stat` before committing.

- **No check caught it, and none of the obvious ones could.** `ansible-lint` passes — a
  valid Jinja template is still valid when nothing renders it. `--syntax-check` never reads
  templates. `scripts/test-claude-loop-tick.sh` never reads Ansible. What caught it was the
  lint line: `193 files processed of 203` where the run before said `192 of 202`. A file
  count that rises after a commit that deletes nothing.

- **So diff the numbers, not the prose.** Two runs of the same command produce
  identically-shaped output; the verdict line says `0 failures` both times and only the
  counts carry the signal. Before comparing two runs, say which number should change and by
  how much, then look. This only works if the check prints what it examined — which is the
  standing rule in `.github/workflows/ansible-validate.yml`, earning its keep somewhere
  nobody planned.

- **And name what the number is counted over, or the rule generates false alarms.** A line
  count quoted as "+70" from `git diff --stat origin/main` is the branch against `main`;
  the same change reported by `git show --stat` is 19, because it is one commit. Both are
  correct and they disagree, which cost a real stop-and-read on a push. An unstated
  denominator turns a good rule into noise, and noise is what teaches people to wave the
  next mismatch through. Quote the command with the number.

- **Ask a question that can return more than one answer.** `git merge-base --is-ancestor`
  answers "not in `main`" for every **squash-merged** commit, however completely the content
  landed — squash writes a new SHA, so the original is never an ancestor. It looks like a
  verification and cannot fail. Check for the content: `git show origin/main:<path>` and
  grep for the thing the commit was supposed to add. The same trap waits behind any history
  rewrite — rebase, cherry-pick, filter — not just squash.


## A required status check with a `paths:` filter hangs every PR that misses it (PET-399)

- **A path-filtered workflow does not report "skipped" to branch protection — it reports
  nothing at all.** GitHub holds the PR at `Expected — waiting for status to be reported`
  and the merge button stays disabled forever. There is no timeout and nothing goes red, so
  the PR looks like it is still building. `ansible-validate` carried
  `paths: ["ansible/**", …]`, which would have made every Terraform-only and docs-only PR
  permanently unmergeable the moment it became required.

- **Check the trigger before you add a check to `required_status_checks`.** The rule is
  narrow and absolute: a required check must run on *every* PR. `terraform.yml` gets this
  right with a bare `pull_request: {}`, which is why `validate` and `gate` have been safe as
  required checks for as long as they have.

- **The two workarounds both cost more than they save.** A second always-running job that
  reports the same context name is a green check that examined nothing, wearing the name of
  one that does — the exact failure PET-298, PET-317, PET-360, PET-363, PET-372 and PET-374
  all share. An early-exit step inside the job is honest only while someone keeps its log
  line honest. Dropping the filter costs about two minutes of hosted runner on a PR that
  changed no Ansible, and the job then means one thing: the whole tree was examined.

- **`push` filters are unaffected.** Nothing gates `main`, so `ansible-validate` keeps its
  `paths:` filter on `push` and drops it only on `pull_request`.

## Branch protection in a one-person org (PET-399)

- **`enforce_admins: true` plus one required review means NOTHING can ever merge.** GitHub
  forbids approving your own pull request, so in an org of one the author cannot approve,
  the admin bypass is gone, and there is nobody left to ask. It deadlocked this repo for an
  hour on 2026-09-12 and left four pull requests unmergeable (#293, #294, #295,
  `petedio-vault#23`). The symptom is `mergeStateStatus=BLOCKED` with
  `reviewDecision=REVIEW_REQUIRED` and no way forward. **Keep `enforce_admins` false here.**

- **It was never the control anyway.** The thing being constrained is a bot identity, and a
  GitHub App is not a repo admin — `required_approving_review_count: 1` binds it with
  `enforce_admins` off. Turning it on only constrained Pedro, which conflated "make the
  rule real" with "make the rule universal".

- **`BLOCKED` describes the protected path, not what a given identity can do.** A pull
  request showed `mergeStateStatus=BLOCKED` / `reviewDecision=REVIEW_REQUIRED` and an admin
  token merged it anyway, because `enforce_admins` was false. So a check that reads those
  two fields and concludes "the merge gate held" proves nothing: it has to be made with the
  identity that would actually do the merging.

- **Branch protection is a full-replacement `PUT`, so reverting one field silently drops
  every field you did not resend.** PET-397 made `ansible-validate` a required status check.
  Reverting `enforce_admins` a day later took it back out, because the revert re-sent the
  protection object without the contexts. Nothing reported it: the job still runs on every
  pull request and still goes green.
  `--jq '.required_status_checks.contexts'` answers `["validate","gate"]` (PET-418).

- **That is worse than a check known to be advisory.** An advisory check is understood to be
  advisory; this one was *believed* to be required, by a runbook that said so in writing.
  A green tick whose gate was removed by an unrelated change is the same shape as the six
  green-over-nothing tickets, arriving through configuration rather than code.

- **So `PATCH` the sub-resource, and read it back.** `PATCH
  /branches/main/protection/required_status_checks` changes the contexts without rewriting
  the object. After any protection change, read the contexts back — the write succeeding
  tells you nothing about what survived it. Neither this setting nor the fork-PR approval
  policy is in Terraform, so nothing else will notice the drift; the fork-PR policy is not
  even exposed by the REST API, so it cannot be checked by a script at all.

- **`PUT /repos/{owner}/{repo}/pulls/{n}/merge` has no dry-run form.** A call described as
  a gate test merged PR #292 for real. To test a merge gate without merging, read
  `mergeStateStatus` and `reviewDecision` — and to test what an identity can do, point it at
  a throwaway branch carrying the same rule, never at `main`, where a merge triggers
  apply-on-merge.

## A private repo in this org cannot be protected at all (PET-457)

`PeteDio-Labs` is on the **Free** plan (`gh api orgs/PeteDio-Labs --jq .plan.name`). Branch
protection and rulesets are both paid features for a private repository, so every private
repo answers **403**, not 404:

```bash
gh api repos/PeteDio-Labs/petedio-vault/branches/main/protection
# {"message":"Upgrade to GitHub Pro or make this repository public to enable this feature."}
gh api repos/PeteDio-Labs/petedio-vault/rulesets        # same 403
gh api orgs/PeteDio-Labs/rulesets                       # "Upgrade to GitHub Team"
```

- **403 and 404 mean opposite things, and a sweep that reads only the exit code merges
  them.** 404 is "this branch could be protected and is not" — a decision nobody made. 403
  is "this plan does not sell protection here" — a decision no configuration can carry out.
  Reporting both as *unprotected* hides thirteen of thirty-seven repos behind a word that
  sounds like a choice.
- **Three of the four repos that deploy to a live host on push to `main` are private**:
  `petedio-media-control` (237), `petedio-palworld-panel` (234) and `co-latro-admin`. No
  required check can be added to any of them. The options are the plan, the repo's
  visibility, or accepting it in writing — not a protection setting.
- **`can_approve_pull_request_reviews` is free and repo-level, and it works on private
  repos.** `GET /repos/{owner}/{repo}/actions/permissions/workflow` reads it. A workflow that
  can approve a pull request defeats a required review without touching protection, so read
  it alongside protection rather than after it.
- **`scripts/repo-protection-verify.sh` reads all of it back** against a declared table and
  exits non-zero on drift. `scripts/test-repo-protection-verify.sh` feeds its comparison
  recorded objects, including the `enforce_admins` deadlock no live repo can reproduce.

## `MERGED` is a fact about the pull request, not about what is on `main`

A squash-merge takes **the head the pull request had when the button was pressed**. Commits
pushed to the branch after that can sit on origin, reachable, with the PR showing `MERGED` and
`main` carrying an earlier draft.

That happened to `petedio-vault#26` on 2026-09-12. Three correction commits were on the branch
at `b26eeec`; the PR merged at `d8082a81`, its first commit. `main` kept a note whose claims had
been disproved an hour earlier and whose own subject is stale copies.

```bash
gh pr view <n> -R <repo> --json state,mergedAt          # MERGED — true, and useless
gh pr view <n> -R <repo> --json headRefOid              # what actually merged
git ls-remote origin refs/heads/<branch>                # what the branch had
```

**Verify the merged CONTENT, not the merge state.** Grep `main` for the sentence, the guard,
the function that was supposed to land:

```bash
git show origin/main:path/to/file | grep -c 'the thing that should be there'   # want 1
git show origin/main:path/to/file | grep -c 'the thing that should be gone'    # want 0
```

⚠ **Check for what should be ABSENT as well as present.** A restored file and a stale file both
answer 1 to the first grep.

Two related traps, both seen the same night:

- ⚠ **`git log origin/main..<branch>` lists every commit after a squash**, including the ones
  whose content landed, because squash writes a new SHA. It is not evidence that anything is
  missing. `git merge-base --is-ancestor` has the same problem from the other direction.
- ⚠ **A push reported from `git rev-parse --short HEAD` is the LOCAL sha.** It is right whenever
  the push succeeded, so it reads as verification and is not. It said nothing about whether the
  pull request had the commits. Ask the remote: `git ls-remote origin refs/heads/<branch>`.

## A thing that holds a copy of a fact is only ever wrong in the direction nobody is looking

The most general trap here, and the one the others are instances of. Whenever something
stores an *answer* rather than asking the *source*, the copy can drift — and it drifts
silently, because the whole point of the copy was that nobody re-checks it.

Seen five times on 2026-09-12 alone, in five unrelated systems:

- **`lab-verify.sh`** printed `all 0 present` as a **pass**. The count was a copy of "how
  many models are declared", and an empty declaration read as a satisfied one (PET-419).
- **`ansible-lint .`** answered `0 findings` over `0 files` and exited 0 (PET-397).
- **`git merge-base --is-ancestor`** answers "not in `main`" for every squash-merged commit,
  however completely the content landed. It looks like verification and cannot fail.
- **The loop's prompt** rendered `(the work item has no description)` because the broker read
  a field Plane does not return. A **read failure** was indistinguishable from a **fact about
  the item**, and the reader had no way to tell (PET-424).
- **A state file mirroring `gh pr list`** went stale three times in twenty minutes, because
  the person merging was not the one maintaining the file. ⚠ **This one is worth more than
  the other four**: the convention that created it had been written, by the same author, four
  hours earlier — and it was a rule *about staleness*. An instance where the author of the
  rule broke it in the same session says more than four found in someone else's code. Knowing
  the trap is not protection from it; only deferring to the source is.

### The copy is often your own working state (PET-430)

The instances above are copies of *someone else's* fact. The nastier ones are copies of your
own, because a command that defaults to "wherever you are" never announces which state it used
— and that is the state you are least likely to re-read, since you believe you know where you
are standing. Five in one night, across four different tools:

- **`git checkout <ref> -- .`** writes the INDEX. A file deleted on your branch comes back
  staged, and `git checkout HEAD -- .` will not remove it. It resurrected the sudo grant
  PET-408 exists to delete, into a commit whose message described something else.
- **`git checkout -b <name>`** with no base takes whatever is checked out. It branched a
  caller edit off an unrelated docs branch, bundling a change that could land immediately into
  the one branch with the tightest ordering constraint.
- **A named base can still be stale.** `git checkout -b x origin/HEAD` in a clone nobody has
  fetched is five commits behind and looks entirely correct. Naming the base is necessary and
  not sufficient: `git fetch` first, and `git diff --stat <base> HEAD` before handing the
  branch to anyone.
- **`git rev-parse --short HEAD` to report a push** prints the LOCAL sha, which is right
  whenever the push succeeded — so it cannot report the case it exists to report. Ask the
  remote: `git ls-remote origin refs/heads/<branch>`.
- **A filter that summarises hides the column that distinguishes.** A run sweep matching
  `reconcile` caught `infra-reconcile` too, and printed repo/time/conclusion without the
  workflow NAME — producing an "anomaly" that dissolved the moment the dropped column was
  restored.

**The rule, and it is the same rule twice:** name the base, and refresh it. Print the column
that distinguishes, not the column that summarises. `git diff --stat <base> HEAD` is the first
applied to a branch; a run list's `name` field is the second applied to a query.

⚠ Every one of these was committed by someone who had read this section. Two were committed by
its authors, hours after writing it. The defence is not vigilance — it is asking a question
whose answer could come back either way.

**The rule:** prefer deferring to the source over mirroring it. Where a copy is unavoidable,
make it carry what it was computed *over* — `0 of 135 examined` rather than `0` — so an empty
corpus and an empty result cannot look alike. And never let "there is nothing" and "I could
not read it" render as the same string.

## A journal line's timestamp is when journald committed it, not when it was written (PET-431)

A process that prints a prompt and waits writes text with no newline. journald commits a
stdout record at a newline, at its line-length limit, or when the stream closes — so the
prompt sits in a buffer, invisible, until the process dies, then lands stamped with the
**stop** time. Reproduced on claude-247:

```
21:08:42  Started claude-remote-iac.service
21:08:42  The session keeps running on this machine. …   ← written at 21:08:42
21:09:40  Stopping claude-remote-iac.service
21:09:40  Enable Remote Control? (y/n)                   ← also written at 21:08:42
```

Two diagnoses read the 2026-09-12 copy of that last line as written at the stop, and reached
opposite conclusions from the same wrong premise. PET-427 decided the server stopped because it
wanted a terminal. PET-431 decided the line was a shutdown artifact and the unit had served
for fifteen hours. It had waited at the prompt the whole time, and a hand-started `claude`
had done the serving. journald records the truth in a field the default output hides:

```bash
journalctl _SYSTEMD_INVOCATION_ID=<id> -o json | jq '{MESSAGE, _LINE_BREAK}'
# "_LINE_BREAK": "eof"   the record was cut by the stream closing, not by a newline
```

**The rule:** before a log line's position or timestamp counts as evidence of *when* something
happened, check `_LINE_BREAK`; `eof` means written at an unknown earlier time. And before a
string counts as a *marker*, find what prints it — `grep -a` on the binary takes seconds. The
"ready banner" `lab-verify` trusted is printed by exactly one piece of server code: the consent
prompt that blocks the server.

## `git bundle create - <a>..<sha>` writes a bundle with no refs

Moving a branch between machines that share no remote. 247's work once reached GitHub by
bundle; since the 2026-10-19 cutover a session there writes no code for a PR, so this applies
only when you move a branch by hand. A revision range with no ref name produces a **valid, empty**
bundle:

```bash
git bundle create - 29c2e5c..a77f032          # 112 bytes, "The bundle contains these 0 refs"
git bundle create - 29c2e5c..my-branch        # 7.8 KB, one ref — correct
```

`git bundle verify` says `is okay` for the empty one, because it *is* a well-formed bundle.
The tell is the **byte count**: three commits are not 112 bytes. Name the branch, and read
the size before trusting the transfer. Hit twice in one evening.

## A push that reports success from a variable instead of an exit status

```bash
git push origin from247/x:refs/heads/y        # FAILED — unqualified refspec
echo "  pushed: $(git rev-parse --short HEAD)"   # printed "pushed: dc6dfea" anyway
```

The echo read the *local* SHA and never looked at `$?`. It would have told a colleague their
branch was on origin when it was not. Verify a push by **asking the remote** —
`git ls-remote origin refs/heads/<branch>` — rather than asking your own shell what it hoped
it did. This is the green-over-nothing bug in a one-line helper, four hours after the lesson
about it was written down.

## An `else` that means failure is a trap the moment a third case exists

```sh
[ "$verdict" = "OK" ] && ok "$name" "$detail" || bad "$name" "$detail"
```

`OK` to `ok`, **everything else to `bad`**. Correct for two verdicts, wrong the instant a
`SKIP` is added — and the `SKIP` was added four lines above, so a deliberate skip would have
reported red (PET-419).

Nobody auditing that line would have flagged it, because it *is* correct for the inputs it
had. It was found by emitting a third value and running it. Switch on the cases explicitly,
and make an unrecognised value a **fault** rather than a pass: a script disagreeing with
itself has no business returning green.

## Run the commands CI runs, not one of them

`bun run test:run` passed locally; CI went red on `main`. CI runs **five** steps —
`lint`, `typecheck`, `test:run`, `build`, `build:binary` — and the failure was `tsc`
rejecting a regex capture group as `string | undefined`, which no test execution reaches.

The existing rule (PET-384) says the CI test command is the project's own script, never a
runner chosen because it happens to be installed. This is that rule one level up: **read the
CI workflow's run steps and execute all of them** before pushing something you expect to be
green. One of five is not a dry run.

## The test suite needs `flock`, which macOS does not ship

> **History.** `PET-547` deleted `scripts/test-claude-loop-tick.sh` with the work loop. The
> rule applies to any script with a GNU-only dependency: preflight it.

`scripts/test-claude-loop-tick.sh` reports **52 passed / 0 failed** on 247 and **18 passed /
29 failed** on a Mac. Every one of those failures is `flock: command not found` — the tick
cannot take its lock, so every scenario parks as `busy`.

Nothing is wrong with the code. Run it on the host. The general form bit twice in one day:
GNU grep calls a tee'd log binary where BSD grep does not, and made CI red on a tree that
linted clean locally.

⚠ **A suite that cannot run on one of the two machines that maintain it will eventually be
run there, believed, and acted on.** If you add a harness with a GNU/util-linux dependency,
either preflight it with a clear exit or say so in the header.

## `ignoreNotFound` covers a missing PATH, not a missing KEY

`hashicorp/vault-action`:

```yaml
secrets: kv/data/services/pete-bot github_updates_token | PB_UPDATES_TOKEN
ignoreNotFound: true        # still fails
```

> Unable to retrieve result for `data.data."github_updates_token"`. No match data was found.

The flag tolerates Vault answering **404 for the path**. Here the path exists and has
no such key, so the *selector* finds nothing and the action errors regardless. Use
`continue-on-error: true` on the step for a genuinely optional secret.

⚠ **And put the tolerant step AFTER a strict one against the same Vault.** The strict step
proves Vault is reachable and the role good, so a real outage still fails loudly one step
earlier. A tolerant step first silently swallows an outage. Never put `ignoreNotFound` or
`continue-on-error` on a step that also fetches a required secret — a silently-absent
`discord_token` deploys a bot that cannot log in, green.

## A GitHub App cannot push `.github/workflows/**` without `workflows` permission

```
! [remote rejected] HEAD -> pet-421-…
  (refusing to allow a GitHub App to create or update workflow
   `.github/workflows/ansible-palworld.yml` without `workflows` permission)
```

`contents: write` is not enough; GitHub gates workflow files separately.

> **History.** `PET-547` retired the claude-loop App on 2026-09-30. The same boundary holds
> for the `claude` session Apps on 247, which lack `workflows` on purpose. Only claude-ops's
> App holds it, for Pedro's own sessions (PET-531).

**For the claude-loop App this was a feature — do not grant it (PET-425).** The loop's session
takes its instructions from a Plane work item any org member can write, and a session that
can edit `.github/workflows/**` can change what runs on the self-hosted runner or alter a
required check, arriving as a PR that looks like ordinary work. GitHub is enforcing a
boundary this design wanted and did not think to ask for.

The cost is that the refusal lands *after* a full session has run. Say it in the prompt, and
check the staged diff for `.github/workflows/**` before the push.

## A reusable workflow that asks for more than its caller granted never starts, and leaves no log (PET-430)

- **The run does not fail. It never begins.** If a called workflow's job requests a permission
  the caller did not grant, GitHub rejects the run at validation with conclusion
  `startup_failure`. Measured on a throwaway branch: the same caller pointed at the same
  reusable workflow failed at startup without the grant, and started normally with it.

- **A `startup_failure` produces no logs at all.** Every route returns nothing:

  ```
  gh run view <id> --log          → failed to get run log: log not found
  gh run view <id> --log-failed   → nothing
  gh api .../runs/<id>/attempts/1/logs → 404
  ```

  The message naming the offending permission — *"requesting 'X', but is only allowed 'Y'"* —
  **exists only in the web UI.** The conclusion string `startup_failure` is the entire signal
  available to anything automated. A job that fails before it starts is invisible to every tool
  that reads logs, which is most of them.

- **So widening a reusable workflow's permissions is a two-phase change, in one order only.**
  Grant the scope in *every* caller first — that is a genuine no-op, because the called job's
  own block still strips it — and only then add it to the called job. Reverse the order and
  every caller that has not been updated stops running, including the ones that work today.

- **Count the callers, not the broken ones.** PET-430 began as "five private repos 403 nightly"
  and the fix looked like five edits. Eleven repos call that workflow; the six healthy ones
  would have been taken down by a change made to fix the five sick ones. The set that matters
  is everything that calls the workflow, not everything that currently fails.

- **The asymmetry is worth remembering on its own.** A caller granting *more* than the job
  requests is fine — the job's block narrows it. A job requesting more than the caller granted
  is fatal. Permissions flow downward and can only be reduced, so the caller is always the
  place a grant has to exist first.

## A hot-replugged NIC comes back with no bridge, and every signal stays green (PET-445)

**Symptom.** A node is unreachable on the LAN. Its guests are all running and can
reach each other. `ethtool` says `Link detected: yes` at `1000Mb/s`, the dongle's
link light is lit, `lsusb` shows the device, and the bridge still holds its
address. `pvecm status` on that node fails with `ipcc_send_rec … Unknown error -1`
and the surviving node holds quorum without it.

**Cause.** The NIC dropped off the bus and re-enumerated. `bridge-ports` in
`/etc/network/interfaces` is applied at `ifup`, **not on hotplug**, so the
interface returns as an orphan with no master. Frames arrive and are dropped at
an unbridged port. The config was never wrong — only the running state.

**The trap is the green readings.** `ip link set <dev> down/up` restores link
state and **never enslaves anything**, so cycling the interface produces a fresh
`Link detected: yes` over a completely unchanged fault. Reading that as progress
sends you to the cable. On 2026-09-15 a cable was reseated on the strength of it;
the cable was never broken.

**The two signals that are accurate:**

```bash
ip -s link show dev <nic>          # RX packets RISING: frames ARE arriving
ls /sys/class/net/<nic>/master     # No such file: it belongs to no bridge
bridge link show                   # every veth listed, physical uplink absent
```

Frames arriving with no master is the whole diagnosis.

**The fix** is one command, runtime-only, and a reboot would also have done it:

```bash
ip link set <nic> master <bridge>
```

**Prevention.** `roles/pve-node` installs a udev rule, a `pve-rebridge@.service`
unit and `/usr/local/sbin/pve-rebridge`, which reads the declared `bridge-ports`
and re-attaches the NIC on any `add` event. The rule matches `KERNEL=="en*"` on
purpose: a node hotplugs an interface on every container start, and matching all
net devices would queue a unit per container forever. `lab-verify.sh` asserts
every declared bridge-port is a real member of its bridge.

**Both nodes carry this failure mode** — pve02 gained a USB NIC on 2026-09-15 for
the mesh leg, and it is also the node holding the disks and the QDevice-backed
quorum anchor.

## Python 3.13 refuses the Proxmox root CA under `VERIFY_X509_STRICT` (PET-510)

**Symptom.** A Python 3.13 client that pins `/etc/pve/pve-root-ca.pem` fails the handshake
with `CA cert does not include key usage extension`. `curl --cacert` with the same file
succeeds, so the CA looks fine.

**Cause.** Python 3.13 sets `ssl.VERIFY_X509_STRICT` in `ssl.create_default_context()`. The
root CA that `pvecm` generates carries no `keyUsage` extension, and the strict RFC 5280
profile requires one on a CA.

**Fix.** Clear that one flag and keep the rest of the verification:

```python
ctx = ssl.create_default_context(cafile=CA_FILE)
ctx.verify_flags &= ~getattr(ssl, "VERIFY_X509_STRICT", 0)
```

The chain still verifies against the pinned CA, and the hostname check still runs. Never
reach for `CERT_NONE` or `check_hostname = False` instead. `roles/claude-code`'s `pve-get`
does this, and it was tested against pve02: a wrong CA and a wrong hostname are both refused.

## The PR plan comment runs PR-authored Terraform with read credentials (PET-866)

`terraform-plan-pr.yml` plans a same-repo PR into `main` on the runner and comments addresses and counts. It is a deliberate reversal of the PET-104 rule that no PR code reaches credentials, and it holds only because of these layers. Keep all of them.

- **Trigger:** `workflow_run`, so GitHub runs `main`'s copy of the file. A PR cannot edit the steps that hold the token. Vault role `deploy-terraform-plan` binds `workflow_run`, `main` and that file.
- **Providers:** installed from a mirror of `main`'s lock, with `direct` installs excluded and the lock read-only. A PR cannot add `external`, `archive`, `http` or `local`, whatever its HCL says.
- **Two jobs:** `inspect` runs on a GitHub-hosted runner with no credentials and no `id-token`. It reads the PR's Terraform with two guards and posts the refusal comments. `plan` runs on the homelab runner only when `inspect` passes, and checks out the exact merge commit `inspect` examined.
- **Guards:** `scripts/tf-plan-guard.py` is a text allowlist. Reviews found bypasses in HCL syntax one after another (comments between tokens, unquoted labels, `\u` escapes, symlinks, `.gitattributes`). `scripts/tf-plan-inspect.py` parses the merged tree with python-hcl2 and compares it with main's: provider and terraform blocks, Vault blocks, provisioner counts, module sources and resource types. A file the parser rejects is refused. The residual gap is a file python-hcl2 reads differently from Terraform. Expect further bypasses, and never let one guard stand alone.
- **Comment:** addresses only, with every `[instance key]` redacted, because a `for_each` key can carry an evaluated value.
- **Files:** the runner persists between jobs. The plan JSON holds sensitive inputs, so the job writes it owner-only and removes the checkout at the end.
- **No `gh`:** the runner has none. `scripts/tf-plan-gh.py` uses python3 and urllib.

Residual risk: a collaborator's branch can still read any secret `ci-read` allows. A narrower plan-only Vault policy would shrink it.

## A `pull_request` job on the self-hosted runner runs a stranger's code (PET-407)

The runners (232 and 233) sit on the LAN with Vault, Proxmox and Postgres in reach, and this
repository is public. For a `pull_request` event, `actions/checkout` checks out the pull
request's own content, so a job on `runs-on: [self-hosted, ...]` runs it there. The fork-pull-request
policy was "require approval for first-time contributors", which makes one merged contribution
the gate, not membership. A stranger who lands a typo fix then runs code on the runner.

- **No workflow gets a `pull_request` trigger on the self-hosted runner.** Use `ubuntu-latest`,
  or `pull_request_target` with an explicit `ref: main`, and know why.
- **A deploy workflow binds its Vault role to `workflow_dispatch` or `push`, on `main`, and to its
  own workflow file.** See the `sub` rule above (PET-675).
- `ansible-stack.yml` held a `pull_request` syntax-check job on the self-hosted runner. It was
  deleted because `ansible-validate.yml` already syntax-checks every playbook on a hosted
  runner (PET-397). The file itself was removed in PET-888, with the `openfaas-ci` role it
  minted.

## tracerr keeps its mtrace host names

The service is named `tracerr` (MED-12), but the host side still says `mtrace`. The systemd units
`mtrace.service` and `mtrace-allowlist.service`, the `mtrace` user, `/opt/mtrace`, `/etc/mtrace.env`,
`/var/lib/mtrace`, the `mtrace_*` Ansible variables, the Vault key `mtrace_token`, the `mtrace` key in
`secrets/callers.yml`, the `lab_probe mtrace` target and the Uptime Kuma monitor name did not change.
A rename of any of them restarts the service or moves state, so each needs its own PR with an alias
and a check on 237 afterward. To check that the service runs under either name, read `lab_probe mtrace`.

## An apply restarted a guest that a job had stopped on purpose

The `proxmox-lxc` module set `started = var.start_on_boot`, which defaults to true. Terraform read a
stopped guest as drift, so every apply-on-merge started it again. On 2026-12-14 and 2026-12-15,
three merges in a row started staging CT 249 through the `petedio@pam!iac` token, with no site clock
running. The box then ran for hours past its 24 hour limit. A stopped villain decoy, a guest stopped
for a backup, and a hand-stopped container had the same exposure. `started` is now in the module's
`ignore_changes`, so an apply sets the run state at creation only. Terraform cannot take
`ignore_changes` from a variable, so the change covers every guest of the module. To find who started a
guest, run `lab_probe node_tasks node=<node> vmid=<vmid>`, which prints the user and token of each
`vzstart` and `vzstop` task.
