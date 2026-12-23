# Offsite backup of Plane, the Terraform state and the Vault snapshot

An S3 bucket in us-east-2 (account 847547470418) holds a daily copy of four things the lab cannot rebuild.
Before this, no copy of any of them left the lab: vzdump writes to pve01, and MinIO 221 holds the only state.

| Prefix | Source | Host | Job |
|---|---|---|---|
| `plane-db/` | the `plane` database | LXC 231 | `pg_dump -Fc` as the postgres user |
| `plane-files/` | MinIO bucket `plane` | LXC 245 | every object, as one `tar.zst` |
| `tfstate/` | MinIO bucket `tfstate` | LXC 221 | every object, as one `tar.zst` |
| `vault-snapshot/` | the newest `vault-*.snap` in `/var/backups/vault-snapshots` | LXC 223 | the file as written at 02:30 by `roles/vault-snapshot`; older than 26 hours fails the run (`PET-1259`) |
| `status/` | one JSON per job | all four | size, sha256, count, time |

The timer runs at 03:40 UTC. Each run prints what it sent: key, bytes, sha256, count, and that S3 returned the
matching ETag and reported AES-256.

## Design

- **Write-only.** The lab hosts hold a key that can `PutObject` under those five prefixes. It cannot read, list
  or delete, so a burnt host cannot read or erase the copy. Reading uses the admin profile on the Mac.
- **Locked.** S3 Object Lock holds every object version for 14 days in GOVERNANCE mode (`lock_days`). The
  writer cannot delete or overwrite a locked version, so a stolen key cannot replace a good copy with a bad one.
  Each PUT carries `Content-MD5`, which Object Lock requires. Lock never turns off for the bucket (`PET-1259`).
- **Encrypted.** SSE-S3 at rest, TLS only in transit. Terraform state can hold secrets, so the bucket is private.
  I chose SSE-S3 over a KMS key (about $1 a month) and over client-side encryption. A client-side key would have
  to live in Vault, which is in the lab this copy protects.
- **Cost.** Versioning on, 35 days of dailies, noncurrent versions gone after 7 days. A few hundred MB costs cents a
  month. The bucket expires everything at 35 days, so cost stays flat.
- **Not in Vault.** The key is placed on the hosts only. The offsite copy must survive the loss of Vault.

## Set up

1. Apply `environments/offsite-backup` from the Mac (see its README).
2. Run `ansible-playbook playbooks/backup/configure-offsite-backup.yml` from the Mac or 247. The runner cannot
   reach guest containers, so `lab-action` does not run it.
3. Run `scripts/seed-offsite-backup.sh --profile <profile>`. It makes the key, proves it cannot read, list,
   delete or write outside the prefixes, and places it on LXC 231, 245, 221 and 223. A bucket that held a key before the Vault job existed needs `--rotate`.
4. Start each job once: `pct exec <id> -- systemctl start offsite-backup.service`, then read its journal.
5. Run `scripts/offsite-restore-test.sh --profile <profile>`.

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
- **State:** download the archive, extract it, and copy each `*.tfstate` back to its key in the `tfstate` bucket.
  Read `serial` first and keep the highest.

## Limits

`scripts/offsite-restore-test.sh` does not read `vault-snapshot/` yet. To check it, download the newest object
with the admin profile and run `vault operator raft snapshot inspect` on it.

The job reads MinIO through its list API, so it skips old object versions. S3 keeps the history across days. The
single-PUT upload stops at 5 GB, and the script fails with a message before it reaches that.
