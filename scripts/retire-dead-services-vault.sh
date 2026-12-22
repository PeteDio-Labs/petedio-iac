#!/usr/bin/env bash
# retire-dead-services-vault.sh — delete eleven dead kv/services secrets (PET-890, CHG-0017).
#
# Pedro confirmed on 2026-12-22 that all eleven are dead. The protected Vault apply refuses any
# role that writes kv, so the delete is a host step Pedro runs. A dry run changes nothing.
#
# WHAT IT DELETES (permanently, with every version): `vault kv metadata delete`.
#   admin, agent-loop, linear, openfaas, registry, minio-frontend, minio-frontend-ci,
#   minio-admin-ui, usaa-minio, resume-builder, water-fast   (all under kv/services/)
# WHAT IT KEEPS: every other path. It lists kv/services/ before and after and stops with a
# non-zero exit unless exactly the paths it deleted left the list.
#
# It prints paths and counts, never a value. Run it with a tagged root-change token:
#   bash scripts/mint-root-change-token.sh CHG-0017 PET-890
#   VAULT_TOKEN="$(cat ~/.vault-token-root-change)" ./scripts/retire-dead-services-vault.sh          # dry run
#   VAULT_TOKEN="$(cat ~/.vault-token-root-change)" ./scripts/retire-dead-services-vault.sh --apply
# Declare the change in vault_audit_watch_root_changes first, or the audit watch pages on it.
set -euo pipefail
set +x
umask 077

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
export VAULT_ADDR="${VAULT_ADDR:-https://192.168.50.223:8200}"
export VAULT_CACERT="${VAULT_CACERT:-$REPO_ROOT/environments/homelab/vault-ca.crt}"

APPLY=0
for a in "$@"; do
  case "$a" in
    --apply) APPLY=1 ;;
    *) echo "unknown argument: $a" >&2; exit 2 ;;
  esac
done

[ -n "${VAULT_TOKEN:-}" ] || { echo "FAIL: set VAULT_TOKEN to a tagged token from scripts/mint-root-change-token.sh CHG-0017 PET-890" >&2; exit 1; }
for t in vault jq; do command -v "$t" >/dev/null || { echo "FAIL: $t not in PATH" >&2; exit 1; }; done

NAMES=(admin agent-loop linear openfaas registry minio-frontend minio-frontend-ci minio-admin-ui usaa-minio resume-builder water-fast)

# list_services -> one name per line; fails on any Vault error, so an empty list is real.
list_services() {
  local out
  out="$(vault kv list -format=json kv/services)" || { echo "FAIL: cannot list kv/services" >&2; return 1; }
  printf '%s' "$out" | jq -r '.[]' | sort
}

# kv_state PATH -> found or absent; only Vault's own "No value found" counts as absent.
kv_state() {
  local out rc=0
  out="$(vault kv metadata get -format=json "$1" 2>&1)" || rc=$?
  if [ "$rc" = 0 ]; then echo found
  elif printf '%s' "$out" | grep -q "No value found"; then echo absent
  else echo "FAIL: cannot read metadata for $1" >&2; return 1; fi
}

before="$(list_services)" || exit 1
echo "read ${#NAMES[@]} targets; kv/services holds $(printf '%s\n' "$before" | grep -c .) entries before"

fail=0; deleted=()
for n in "${NAMES[@]}"; do
  p="kv/services/$n"
  state="$(kv_state "$p")" || { fail=1; continue; }
  if [ "$state" = absent ]; then echo "absent $p"; continue; fi
  echo "found  $p"
  if [ "$APPLY" = 1 ]; then
    vault kv metadata delete "$p" >/dev/null || { echo "FAIL: delete of $p failed" >&2; fail=1; continue; }
    [ "$(kv_state "$p")" = absent ] && { echo "gone   $p"; deleted+=("$n"); } || { echo "FAIL: $p still present" >&2; fail=1; }
  fi
done

if [ "$APPLY" = 1 ]; then
  after="$(list_services)" || exit 1
  expected="$(printf '%s\n' "$before" | grep -vxF -f <(printf '%s\n' "${deleted[@]:-}" ) || true)"
  if [ "$after" = "$expected" ]; then
    echo "ok: kv/services holds $(printf '%s\n' "$after" | grep -c .) entries after; only the ${#deleted[@]} deleted paths left it"
  else
    echo "FAIL: kv/services after the run differs from before minus the deleted paths" >&2; fail=1
  fi
else
  echo "dry run: pass --apply to delete"
fi
exit "$fail"
