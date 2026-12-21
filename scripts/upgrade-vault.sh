#!/usr/bin/env bash
# upgrade-vault.sh — move Vault on LXC 223 to one named version, with a snapshot first (PET-947).
# Pedro runs it from the Mac. It needs the root token (Keychain item vault-root-token), because a
# raft snapshot and the before-and-after checks read every policy, auth method and mount.
#
#   1. Refuse inside the backup window (02:15 to 03:30 Eastern) unless --force.
#   2. Read Vault: it must be unsealed with the awskms seal, so the restart opens it again.
#   3. Save a raft snapshot to ~/.vault-upgrade-snapshots (0700 directory, 0600 file) and record its
#      SHA-256. Without a non-empty snapshot the script stops before it changes anything.
#   4. Record the policy, auth method, mount and audit device lists.
#   5. Run ansible/playbooks/vault/upgrade-vault.yml, which installs the version and restarts Vault.
#   6. Wait for the version unsealed, read every policy back (Vault 2.0.4 rejects HCL with duplicate
#      attributes, so a policy that no longer parses surfaces here), compare the lists with step 4,
#      and prove the public name still answers (seal-status 200, sys/init 404).
#
# A failure after step 3 prints the snapshot path and the restore steps. A downgrade is never the
# rollback: docs/runbooks/vault-upgrade.md.
#
#   Vault token: $VAULT_TOKEN, else the macOS Keychain item $VAULT_TOKEN_KEYCHAIN_ITEM.
#
# Usage:
#   ./scripts/upgrade-vault.sh --version 2.2.2
#   ./scripts/upgrade-vault.sh --version 2.2.2 --force     # inside the backup window
set -euo pipefail
umask 077

VERSION=""; FORCE=0
while [ $# -gt 0 ]; do
  case "$1" in
    --version) VERSION="${2:?--version needs a number}"; shift 2 ;;
    --force) FORCE=1; shift ;;
    -h|--help) sed -n '2,26p' "$0"; exit 0 ;;
    *) printf 'unknown argument: %s\n' "$1" >&2; exit 2 ;;
  esac
done
case "$VERSION" in
  [0-9]*.[0-9]*.[0-9]*) : ;;
  *) echo "ABORT: pass --version <major.minor.patch>, for example --version 2.2.2." >&2; exit 2 ;;
esac
case "$VERSION" in *[!0-9.]*) echo "ABORT: --version holds only digits and dots." >&2; exit 2 ;; esac

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
export VAULT_ADDR="${VAULT_ADDR:-https://192.168.50.223:8200}"
export VAULT_CACERT="${VAULT_CACERT:-$REPO_ROOT/environments/homelab/vault-ca.crt}"
VAULT_TOKEN_KEYCHAIN_ITEM="${VAULT_TOKEN_KEYCHAIN_ITEM:-vault-root-token}"
SNAP_DIR="${VAULT_UPGRADE_SNAPSHOT_DIR:-$HOME/.vault-upgrade-snapshots}"
PUBLIC="${VAULT_PUBLIC_URL:-https://secrets.pdlab.dev}"

step(){ printf '\n\033[1;36m== %s ==\033[0m\n' "$*"; }
die(){ printf '\033[1;31mABORT: %s\033[0m\n' "$*" >&2; exit 1; }
for t in vault ansible-playbook curl jq shasum; do command -v "$t" >/dev/null || die "$t not in PATH."; done

step "Backup window"
HM="$(TZ=America/New_York date +%H%M)"
if [ "$HM" -ge 0215 ] && [ "$HM" -lt 0330 ] && [ "$FORCE" -eq 0 ]; then
  die "it is $HM Eastern, inside the 02:15 to 03:30 backup window. Run it after 03:30, or pass --force."
fi
echo "  $HM Eastern"

if [ -z "${VAULT_TOKEN:-}" ] && command -v security >/dev/null; then
  if [ "${VAULT_ALLOW_KEYCHAIN_ROOT:-}" = 1 ]; then
    VAULT_TOKEN="$(security find-generic-password -s "$VAULT_TOKEN_KEYCHAIN_ITEM" -w 2>/dev/null || true)"
  else
    echo "PET-1060: scripts no longer read the saved root token from the Keychain by default. Set VAULT_TOKEN to a tagged token from scripts/mint-root-change-token.sh, or set VAULT_ALLOW_KEYCHAIN_ROOT=1 for this run." >&2
  fi
  export VAULT_TOKEN
fi
[ -n "${VAULT_TOKEN:-}" ] || die "no Vault token: set VAULT_TOKEN or the Keychain item $VAULT_TOKEN_KEYCHAIN_ITEM."

step "Read Vault before the change"
vault token lookup >/dev/null 2>&1 || die "Vault rejected the token, or $VAULT_ADDR is unreachable."
STATUS="$(vault status -format=json 2>/dev/null || true)"
[ -n "$STATUS" ] || die "could not read vault status."
SEALED="$(printf '%s' "$STATUS" | jq -r '.sealed')"
SEAL_TYPE="$(printf '%s' "$STATUS" | jq -r '.type')"
OLD="$(printf '%s' "$STATUS" | jq -r '.version')"
echo "  version $OLD, sealed $SEALED, seal type $SEAL_TYPE"
[ "$SEALED" = "false" ] || die "Vault is sealed."
[ "$SEAL_TYPE" = "awskms" ] || die "the seal type is '$SEAL_TYPE', not awskms: a restart would leave Vault sealed."
[ "$OLD" != "$VERSION" ] || { echo "Vault already runs $VERSION. Nothing to do."; exit 0; }

TMP="$(mktemp -d)"; trap 'rm -rf "$TMP"' EXIT
snapshot_lists(){  # <outdir>
  vault policy list | sort > "$1/policies"
  vault auth list -format=json | jq -r 'keys[]' | sort > "$1/auth"
  vault secrets list -format=json | jq -r 'keys[]' | sort > "$1/mounts"
  vault audit list -format=json | jq -r 'keys[]' | sort > "$1/audit"
}
mkdir -p "$TMP/before" "$TMP/after"
snapshot_lists "$TMP/before" || die "could not read the policy, auth, mount and audit lists."
for f in policies auth mounts audit; do
  [ -s "$TMP/before/$f" ] || die "the $f list came back empty, so a comparison would prove nothing."
done
echo "  read $(wc -l < "$TMP/before/policies" | tr -d ' ') policies, $(wc -l < "$TMP/before/auth" | tr -d ' ') auth methods, $(wc -l < "$TMP/before/mounts" | tr -d ' ') mounts, $(wc -l < "$TMP/before/audit" | tr -d ' ') audit devices"

step "Snapshot"
mkdir -p "$SNAP_DIR"; chmod 700 "$SNAP_DIR"
SNAP="$SNAP_DIR/vault-$OLD-before-$VERSION-$(date -u +%Y%m%dT%H%M%SZ).snap"
vault operator raft snapshot save "$SNAP" || die "the snapshot failed. Nothing was changed."
[ -s "$SNAP" ] || die "the snapshot file is empty. Nothing was changed."
SUM="$(shasum -a 256 "$SNAP" | cut -d' ' -f1)"
echo "  $SNAP"
echo "  $(wc -c < "$SNAP" | tr -d ' ') bytes, sha256 $SUM"

on_fail(){
  rc=$?
  if [ "$rc" -ne 0 ]; then
    printf '\n\033[1;31mThe upgrade did not finish.\033[0m The snapshot taken before it: %s\n' "${SNAP:-none}" >&2
    printf 'Read docs/runbooks/vault-upgrade.md, "Roll back". Do not downgrade the package without restoring the snapshot.\n' >&2
  fi
}
trap 'on_fail; rm -rf "$TMP"' EXIT

step "Upgrade to $VERSION"
( cd "$REPO_ROOT/ansible" && ansible-playbook playbooks/vault/upgrade-vault.yml -e "vault_target_version=$VERSION" ) || die "the Ansible play failed."

step "Read Vault after the change"
NOW=""; i=0
while [ "$i" -lt 30 ]; do
  NOW="$(vault status -format=json 2>/dev/null | jq -r 'select(.sealed == false) | .version' 2>/dev/null || true)"
  [ -n "$NOW" ] && break
  i=$((i + 1)); sleep 5
done
[ -n "$NOW" ] || die "Vault is not answering unsealed."
echo "  version $NOW"
case "$NOW" in "$VERSION"*) : ;; *) die "Vault reports $NOW, not $VERSION." ;; esac

vault token lookup >/dev/null 2>&1 || die "the root token no longer works after the upgrade."
snapshot_lists "$TMP/after" || die "could not read the lists after the upgrade."
for f in policies auth mounts audit; do
  if ! diff -q "$TMP/before/$f" "$TMP/after/$f" >/dev/null; then
    echo "  $f differ:" >&2; diff "$TMP/before/$f" "$TMP/after/$f" >&2 || true
    die "the $f list changed across the upgrade."
  fi
done
echo "  policies, auth methods, mounts and audit devices match what they were"
N=0
while IFS= read -r p; do
  # `root` is in the list and has no stored body: the CLI answers "No policy named: root" for it.
  [ "$p" = root ] && continue
  vault policy read "$p" >/dev/null 2>&1 || die "policy '$p' no longer reads. Vault 2.0.4 and later reject HCL with duplicate attributes."
  N=$((N + 1))
done < "$TMP/before/policies"
echo "  read back $N policy bodies (root has none, and stays in the list comparison)"
vault read auth/oidc/config >/dev/null 2>&1 || die "auth/oidc/config does not read after the upgrade."
echo "  auth/oidc/config reads"

step "Public name"
code(){ curl -sS -o /dev/null -w '%{http_code}' --max-time 20 "$@" || echo 000; }
C1="$(code "$PUBLIC/v1/sys/seal-status")"; C2="$(code "$PUBLIC/v1/sys/init")"
echo "  seal-status $C1 (want 200), sys/init $C2 (want 404)"
[ "$C1" = 200 ] || die "the public name does not answer seal-status ($C1). Is the connector up on 223?"
[ "$C2" = 404 ] || die "the edge does not deny sys/init ($C2). Take the name offline: scripts/deploy-vault-tunnel.sh --stop"

printf '\nDone. Vault went from %s to %s. The snapshot stays at %s.\n' "$OLD" "$NOW" "$SNAP"
