# Upgrade Vault (PET-947)

`scripts/upgrade-vault.sh --version <x.y.z>` moves Vault on LXC 223 to one version, with a snapshot first and a read-back after. Run it from the Mac after 03:30 Eastern. The script refuses between 02:15 and 03:30 unless you pass `--force`, because the nightly snapshot timer runs at 02:30 and the backup window follows.

## What the script does

1. Reads Vault. It stops unless Vault is unsealed with the `awskms` seal. A restart opens only that seal: a Shamir Vault would stay sealed with no key on the host.
2. Saves a raft snapshot to `~/.vault-upgrade-snapshots/` (a 0700 directory, a 0600 file) and prints its SHA-256. It stops before any change when the snapshot fails or is empty.
3. Records the policy, auth method, mount and audit device lists.
4. Runs `ansible/playbooks/vault/upgrade-vault.yml`. The play refreshes the HashiCorp apt key, refuses a version `apt-cache madison vault` does not list, installs `vault=<version>-1`, restarts Vault, and waits for that version unsealed.
5. Compares the four lists with step 3, reads every policy back, reads `auth/oidc/config`, and checks the public name: `seal-status` answers 200 and `sys/init` answers 404.

A failure after step 2 prints the snapshot path.

## Before you run it

Read the changelog sections for each version you cross: `CHANGELOG.md` in `hashicorp/vault`. For 2.0.1 to 2.2.2 the entries that touch this lab are:

- **2.0.4: duplicate attributes in HCL are rejected,** in config files and policies. The script reads every policy back after the restart and stops on one that no longer parses.
- **2.0.3: paths with `//`, `/./` or `/../` redirect to the cleaned path.** A client that sends a doubled slash gets a redirect, and a client that does not follow redirects on POST fails.
- **2.1.2 and 2.2.0: policy names containing `.` or `..` segments are rejected,** and exact-deny rules now match role names and paths case-insensitively. Neither matches a policy in `vault-config`.
- **2.2.0: `hcp_link_status` and `hcp_link_resource_ID` left the `sys/seal-status` response.** Nothing in this repo reads them.

## Roll back

A downgrade is never the rollback, because a newer Vault may have migrated storage. Restore the snapshot into the old version:

1. On 223, stop Vault: `systemctl stop vault`.
2. Install the old version: `apt-get install --allow-downgrades vault=<old>-1`.
3. Move the data aside: `mv /opt/vault/data /opt/vault/data.upgrade-<date>`. Create an empty `/opt/vault/data` owned by `vault`, then start Vault. It comes up uninitialized, and the KMS seal opens it once you initialize it.
4. Run `vault operator init -recovery-shares=1 -recovery-threshold=1` and keep the output for the next step only.
5. Restore: `VAULT_TOKEN=<the new root token> vault operator raft snapshot restore -force <snapshot>`. The restore replaces the new, empty data with the snapshot's, so the root token and recovery key from before the upgrade (the Keychain items `vault-root-token` and `vault-unseal-key`) work again, and the new ones stop working.
6. Check `vault status`, sign in, and read `docs/runbooks/vault-resilience.md`, "Restore from a snapshot", for the caution about a rebuilt host.

Keep the aside copy until you have signed in.
