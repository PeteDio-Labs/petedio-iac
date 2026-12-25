# Offsite backup of Plane, the Terraform state, Vault and the platform tier

An S3 bucket in us-east-2 (account 847547470418) holds a daily copy of four things the lab cannot rebuild, and a
weekly copy of the platform tier's vzdump archives.
Before this, no copy of any of them left the lab: vzdump writes to pve01, and MinIO 221 holds the only state.

| Prefix | Source | Host | Job |
|---|---|---|---|
| `plane-db/` | the `plane` database | LXC 231 | `pg_dump -Fc` as the postgres user |
| `plane-files/` | MinIO bucket `plane` | LXC 245 | every object, as one `tar.zst` |
| `tfstate/` | MinIO bucket `tfstate` | LXC 221 | every object, as one `tar.zst` |
| `vault-snapshot/` | the newest `vault-*.snap` in `/var/backups/vault-snapshots` | LXC 223 | the file as written at 02:30 by `roles/vault-snapshot`; older than 26 hours fails the run (`PET-1259`) |
| `vzdump-112/`, `vzdump-119/`, `vzdump-221/`, `vzdump-231/` | the newest `vzdump-lxc-<vmid>-*.tar.zst` in `/srv/backups/dump` | node pve01 | weekly, Sunday from 06:00, one instance per guest; older than 26 hours fails the run (`PET-1259`) |
| `status/` | one JSON per job | every job | size, sha256, count, time |

The daily timers run at 03:40 host time. Each run prints what it sent: key, bytes, sha256, count, and that S3 returned the
matching ETag and reported AES-256.

## Design

- **Write-only.** The lab hosts hold a key that can `PutObject` under the prefixes in `environments/offsite-backup`. It cannot read, list
  or delete, so a burnt host cannot read or erase the copy. Reading uses the admin profile on the Mac.
- **Locked.** S3 Object Lock holds every object version for 14 days in GOVERNANCE mode (`lock_days`). The
  writer cannot delete or overwrite a locked version, so a stolen key cannot replace a good copy with a bad one.
  Each PUT carries `Content-MD5`, which Object Lock requires. Lock never turns off for the bucket (`PET-1259`).
- **Encrypted.** SSE-S3 at rest, TLS only in transit. Terraform state can hold secrets, so the bucket is private.
  I chose SSE-S3 over a KMS key (about $1 a month) and over client-side encryption. A client-side key would have
  to live in Vault, which is in the lab this copy protects.
- **Cost.** Versioning on, 35 days of dailies, noncurrent versions gone after 7 days. A few hundred MB costs cents a
  month. The vzdump copies dominate: five weekly copies of four archives. At S3 Standard's $0.023 per GB-month,
  each 1 GB archive costs about $0.12 a month, so read the sizes before the first run. The bucket expires everything at 35 days, so cost stays flat.
- **Not in Vault.** The key is placed on the hosts only. The offsite copy must survive the loss of Vault.

## Set up

1. Apply `environments/offsite-backup` from the Mac (see its README).
2. Run `ansible-playbook playbooks/backup/configure-offsite-backup.yml` from the Mac or 247. The runner cannot
   reach guest containers, so `lab-action` does not run it.
3. Run `scripts/seed-offsite-backup.sh --profile <profile>`. It makes the key, proves it cannot read, list,
   delete or write outside the prefixes, and places it on LXC 231, 245, 221 and 223 and on pve01. A bucket that
   held a key before the Vault and vzdump jobs existed needs `--rotate`.
4. Size the vzdump archives on pve01 before their first run:
   `for v in 112 119 221 231; do ls -t /srv/backups/dump/vzdump-lxc-$v-*.tar.zst | head -n1 | xargs du -h; done`.
   Stop if any archive is over 5 GB, because the single PUT refuses it.
5. Start each job once and read its journal: `pct exec <id> -- systemctl start offsite-backup.service` for the
   four LXCs, and `systemctl start offsite-backup-vzdump-<vmid>.service` on pve01 for each platform guest.
6. Run `scripts/offsite-restore-test.sh --profile <profile>`.

## Restore test

`scripts/offsite-restore-test.sh` downloads the newest copy of each job and checks age, sha256 against the
host's record, and the content: `pg_restore` into a scratch Postgres when Docker runs, the file count of the
Plane archive, and a JSON parse of every state file. It exits 1 on any miss and prints how many checks it ran.
Run it after setup and once a month.

## Restore

- **Plane database:** `aws s3 cp s3://<bucket>/plane-db/<file> .`, then `pg_restore -d plane --clean --no-owner <file>`
  on LXC 231 with Plane stopped.
- **Plane files:** download the archive, then `zstd -dc <file> | tar -xf - -C <dir>` and copy each file into the
  MinIO bucket `plane` with `mc` or `rclone`.
- **A platform guest:** download the newest `vzdump-<vmid>/` object to `/srv/backups/dump` on a node, rename it
  to the `vzdump-lxc-<vmid>-<date>.tar.zst` form, and run `pct restore <vmid> <file> --storage local`. Read the
  `proxmox-ops` skill first.
- **State:** download the archive, extract it, and copy each `*.tfstate` back to its key in the `tfstate` bucket.
  Read `serial` first and keep the highest.

## Limits

`scripts/offsite-restore-test.sh` does not read `vault-snapshot/` or the `vzdump-*` prefixes yet. To check the
Vault copy, download the newest object with the admin profile and run `vault operator raft snapshot inspect` on
it. To check a vzdump copy, compare its sha256 with `status/vzdump-<vmid>.json`, then `zstd -t` it.

The vzdump copy is the newest archive by time. For a pve03 guest, the 07:45 UTC job stops it and `pve01-nightly` at 08:15 UTC takes a
snapshot-mode copy, so the newest copy is normally crash-consistent, like a power cut, not a clean stop. Postgres and MinIO
recover from that. The copies of 112 and 119 hold their secrets, which the admin profile can read.

Each vzdump instance allows one upload two hours (`offsite_backup_max_time_s`). The 20-minute stagger spreads the
four uploads, but a slow one can overlap the next. Compare the sizes in setup step 4 with the uplink speed.

The `latest` source skips a file modified in the last 10 minutes, because the Vault snapshot job writes straight
to its final name.

The job reads MinIO through its list API, so it skips old object versions. S3 keeps the history across days. The
single-PUT upload stops at 5 GB, and the script fails with a message before it reaches that.
