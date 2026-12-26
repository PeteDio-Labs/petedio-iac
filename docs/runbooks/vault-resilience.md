# Runbook — Vault resilience: audit device + raft snapshot backups (PET-109)

> **Corrected 2026-09-10 (PET-385).** The manual-unseal passages are history: the pete-pi-1 `vault-unseal.timer` and the Mac launchd agent reopen Vault over the HTTP API after the nightly seal (PET-373).
>
> **Corrected 2026-12-25.** Vault unseals itself through AWS KMS since 2026-11-18 (`PET-946`), and both watchers are retired. See [vault-kms-seal.md](vault-kms-seal.md).

Vault (.223) is the platform root of trust (CI creds, DB passwords, Cloudflare tokens, SSH
keys). This runbook covers the three resilience gaps closed in PET-109 and the **operator
steps** to bring them up safely. The autonomous loop authored the code; **applying any of
this is operator-only** (it touches live Vault + MinIO).

What's in the repo now:
- **Audit device** — `vault-config/audit.tf` (`vault_audit` file device) + audit dir &
  logrotate in `ansible/playbooks/vault/configure-vault.yml`.
- **Raft snapshot backups** — `vault-snapshot` policy + AppRole (`vault-config`), and the
  `vault-snapshot` Ansible role + `playbooks/vault/vault-snapshot.yml` (timer → MinIO).

---

## ⚠️ Read first: the audit-device fail-closed footgun

Once **any** audit device is enabled, Vault is **fail-closed**: if it cannot write to a
configured audit device, it **stops serving requests** (returns 500s) until it can. So:

- The log path (`/opt/vault/logs`) **must exist and be writable by `vault`** *before* the
  `vault_audit` resource is applied — that's why `vault/configure-vault.yml` runs first.
- Rotation must **reopen** the file (we send `SIGHUP` via logrotate `postrotate`), never
  rename/truncate it out from under Vault.
- Keep an eye on disk on .223 — a full disk on the audit volume will wedge Vault. (The
  log lives on the rootfs today; a single device is the homelab tradeoff.)

---

## Apply order (operator) — do NOT reorder

```sh
# 0. Pre-reqs: VAULT_ADDR/VAULT_CACERT/VAULT_TOKEN (root) in env for the vault-config apply
#    (see environments/homelab/vault-config/README.md), and AWS_* MinIO creds.

# 1. Host config first — creates /opt/vault/logs (vault-owned) + the logrotate config so the
#    audit path is writable BEFORE the device is enabled.
ansible-playbook ansible/playbooks/vault/configure-vault.yml

# 2. Vault config — enables the audit device and creates the vault-snapshot policy + AppRole.
cd environments/homelab/vault-config && terraform init && terraform plan   # review!
terraform apply
cd -

# 3. MinIO target — creates the bucket (versioned) and a SCOPED svcacct (this bucket only),
#    and seeds kv/services/vault-snapshots (access_key/secret_key, which the snapshot script
#    reads). The Mac runs it on Pedro's word (PET-511).
./scripts/seed-minio-221.sh

# 4. Seed the vault-snapshot AppRole creds on .223 (root-only, 0600). The script mints the
#    secret_id, writes role_id and secret_id to /etc/vault-snapshot/ over SSH on stdin, proves
#    the login on 223, and never prints the secret_id (PET-790). The Mac runs it on Pedro's
#    word. To replace the secret_id later, pass --rotate.
./scripts/seed-vault-snapshot-approle.sh

# 5. Install the timer.
ansible-playbook ansible/playbooks/vault/vault-snapshot.yml
```

### Verify

`<minio-alias>` is any `mc` alias for `http://192.168.50.221:9000`, on a host that has `mc`. List yours with `mc alias list`. The Vault host needs no `mc`: the snapshot script signs its own S3 requests with `curl --aws-sigv4` (`PET-800`, because `dl.min.io` returns 410 Gone for `mc`).

```sh
vault audit list                                   # 'file/' present
systemctl list-timers vault-snapshot.timer         # scheduled
systemctl start vault-snapshot.service             # run once now
journalctl -u vault-snapshot.service -n 30         # "ok"; no secret in the log
mc ls <minio-alias>/vault-snapshots                # a vault-<ts>.snap object
```

---

## Restore from a snapshot

`vault operator raft snapshot restore` **overwrites the cluster's data** with the snapshot.
Do it deliberately, on an **unsealed** Vault, with the root token.

```sh
# Pull the desired snapshot back from MinIO.
mc cp <minio-alias>/vault-snapshots/vault-<ts>.snap /tmp/restore.snap

export VAULT_ADDR=https://192.168.50.223:8200
export VAULT_CACERT=/opt/vault/tls/vault.crt
export VAULT_TOKEN=<root token>

vault operator raft snapshot restore /tmp/restore.snap
```

> [!CAUTION]
> Restore replaces ALL current Vault data with the snapshot's. On a fresh/rebuilt 223:
> bring Vault up with `vault/configure-vault.yml`, `vault operator init` a new cluster (or
> recover with the original unseal/recovery keys), unseal, then restore. The snapshot
> includes secrets + auth/policy config but NOT the unseal keys — keep those in the
> password manager. After a rebuild you re-seed the AppRole secret_id (step 4 above).

---

## Ergonomics (lower priority — notes only)

- **A reboot of .223 needs no unseal.** Vault opens itself through AWS KMS
  ([vault-kms-seal.md](vault-kms-seal.md)). That needs AWS and the internet, so check both if it
  stays sealed.
- **`vault-ca.crt` rotation breaks every consumer at once.** The listener cert is a 10-year
  self-signed CA committed at `environments/homelab/vault-ca.crt`; every client/CI job/the
  postgres provider verifies against it. When it rotates (regenerated by
  `vault/configure-vault.yml` only if `/opt/vault/tls/vault.crt` is removed), **re-fetch and commit
  the new `vault-ca.crt` in the same change**, and expect all consumers to need the new CA
  simultaneously — coordinate it, don't do it piecemeal.
