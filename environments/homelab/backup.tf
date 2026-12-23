# Nightly vzdump job for the guests on pve01 (PET-834).
#
# pve02 and pve03 each carry a hand-made job (07:30 and 07:45 UTC). pve01 joined the
# cluster on 2026-10-23 (PET-528) with no job, so CT 246 has no backup. This declares the
# pve01 job as config. It does not import the other two: they run in different modes and
# the pve03 job excludes 247, which has its own weekly job (PET-1241), so declaring them is a separate change.
#
# Mode is snapshot because ollama-246 sits on pve01's `local-lvm` (LVM thin), which
# snapshots. A directory store would need `stop` (vault/Systems/backups-and-vzdump-modes.md).
# Schedule is 08:15 UTC (3:15 AM Eastern in winter) so the run starts after the pve02 and pve03 jobs and does not compete
# with them for the NFS store. Retention is the cluster default, so no prune_backups.
#
# GATED, like pool.tf. Two hand steps must happen before MANAGE_BACKUP_JOB=true:
#   1. The IaC token must hold the privileges that create a cluster backup job.
#      Unverified; a 403 on create would otherwise fail apply-on-merge for everything.
#   2. pve01 must mount the ollama-backups store. The storage is a `dir` at
#      /mnt/ollama-backups, and pve01 serves the data from /srv/backups, so pve01 needs
#      a bind mount (docs/runbooks/pve01-cutover.md, "After it passes"). Without it the
#      storage is inactive on pve01 and the job fails each night.
# Run the plan with the gate on and read it before you set the repo variable.

resource "proxmox_backup_job" "pve01" {
  count = var.manage_backup_job ? 1 : 0

  id       = "pve01-nightly"
  node     = "pve01"
  all      = true
  schedule = "*-*-* 08:15"
  storage  = "ollama-backups"
  mode     = "snapshot"
  compress = "zstd"
  enabled  = true

  notes_template = "{{guestname}} ({{node}})"
}

# plex-remote (244) backs up weekly, keeping two copies (MED-11, Pedro's decision 2026-11-15).
#
# pve03's hand-made 07:45 job covers every guest except 247, so 244 was in it nightly.
# backup/configure-backup-plex-remote.yml adds 244 to that job's exclude list. This job takes its place.
#
# Mode is stop. 244's rootfs sits on pve03's `local` directory store, which cannot snapshot, so a
# running backup would need the guest quiet anyway. The job stops 244 for the length of the dump,
# so the Sunday 09:00 UTC slot sits clear of the 07:45 job and the pve01 08:15 job. Friends who stream
# in that hour lose the server for a few minutes.
#
# Gated by the same flag as the pve01 job, since it needs the same grant on ollama-backups.
resource "proxmox_backup_job" "plex_remote_weekly" {
  count = var.manage_backup_job ? 1 : 0

  id       = "plex-remote-weekly"
  node     = "pve03"
  vmid     = ["244"]
  schedule = "sun 09:00"
  storage  = "ollama-backups"
  mode     = "stop"
  compress = "zstd"
  enabled  = true

  prune_backups = {
    "keep-last" = "2"
  }

  notes_template = "{{guestname}} ({{node}})"
}

# claude-247 backs up weekly (PET-1241). It holds vault-breakglass and Pedro's phone SSH, and its
# newest archive was about 100 days old, so the patch gate refused the rest batch.
#
# Mode is stop. 247's rootfs is a raw file on pve03's `local` directory store, which cannot
# snapshot. Sunday 10:00 UTC sits clear of the 07:45 nightly job, plex-remote at 09:00 (its Kuma window
# ends 09:25) and the Saturday patch windows. The stop ends a Remote Control session once a week.
# The patch gate allows this guest 192 hours (patch-guests.yml).
resource "proxmox_backup_job" "claude_247_weekly" {
  count = var.manage_backup_job ? 1 : 0

  id       = "claude-247-weekly"
  node     = "pve03"
  vmid     = ["247"]
  schedule = "sun 10:00"
  storage  = "ollama-backups"
  mode     = "stop"
  compress = "zstd"
  enabled  = true

  prune_backups = {
    "keep-last" = "2"
  }

  notes_template = "{{guestname}} ({{node}})"
}
