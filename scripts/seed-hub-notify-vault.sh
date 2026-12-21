#!/usr/bin/env bash
# seed-hub-notify-vault.sh — give the watchdogs a token for the Discord hub and nothing else.
#
#   kv/services/hub-notify   notify_token
#
# WHY A COPY. The hub's token is pete-bot's notify_bearer_token. It opens POST /v1/notify and
# POST /v1/post and nothing else. kv/services/pete-bot also holds the Discord bot token and the
# merge desk's App key, so a deploy role must not read that record. This script copies the one
# field into a record of its own, and the deploy-metrics and deploy-lab-watchdog roles read that.
# Rotating the token in pete-bot means running this again with --rotate, then both deploys.
#
# It reads, never prints: lengths and field names only. The value moves through a 0700 temp dir
# and Vault's stdin, never argv. It creates the path with check-and-set 0, so a second run
# neither overwrites nor loses another writer's field. Without --rotate a present value stays.
#
# THE ORDER:
#   1. the vault-config apply that adds services/hub-notify to deploy-metrics and
#      deploy-lab-watchdog (deploy-hosts.tf). Seeding first is safe: nothing reads it yet.
#   2. this script
#   3. dispatch deploy-metrics.yml and deploy-lab-watchdog.yml (no Mac step)
#   4. on each host, `sudo metric-alerts --test` and `sudo lab-watchdog --test`
#
#   Vault token: $VAULT_TOKEN, else the macOS Keychain item $VAULT_TOKEN_KEYCHAIN_ITEM.
#
# Usage:
#   ./scripts/seed-hub-notify-vault.sh [--rotate]
set -euo pipefail
umask 077

ROTATE=0
case "${1:-}" in
  "") ;;
  --rotate) ROTATE=1 ;;
  -h|--help) sed -n '2,29p' "$0"; exit 0 ;;
  *) printf 'unknown argument: %s\n' "$1" >&2; exit 2 ;;
esac

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
SOURCE=kv/services/pete-bot
SOURCE_FIELD=notify_bearer_token
TARGET=kv/services/hub-notify
TARGET_FIELD=notify_token
VAULT_TOKEN_KEYCHAIN_ITEM="${VAULT_TOKEN_KEYCHAIN_ITEM:-vault-root-token}"

export VAULT_ADDR="${VAULT_ADDR:-https://192.168.50.223:8200}"
export VAULT_CACERT="${VAULT_CACERT:-$REPO_ROOT/environments/homelab/vault-ca.crt}"

step(){ printf '\n\033[1;36m== %s ==\033[0m\n' "$*"; }
die(){ printf '\033[1;31mABORT: %s\033[0m\n' "$*" >&2; exit 1; }

for t in vault jq; do command -v "$t" >/dev/null || die "$t not in PATH."; done

step "Vault"
if [ -z "${VAULT_TOKEN:-}" ] && command -v security >/dev/null; then
  if [ "${VAULT_ALLOW_KEYCHAIN_ROOT:-}" = 1 ]; then
    VAULT_TOKEN="$(security find-generic-password -s "$VAULT_TOKEN_KEYCHAIN_ITEM" -w 2>/dev/null || true)"
  else
    echo "PET-1060: scripts no longer read the saved root token from the Keychain by default. Set VAULT_TOKEN to a tagged token from scripts/mint-root-change-token.sh, or set VAULT_ALLOW_KEYCHAIN_ROOT=1 for this run." >&2
  fi
fi
[ -n "${VAULT_TOKEN:-}" ] \
  || die "no VAULT_TOKEN and no Keychain item '$VAULT_TOKEN_KEYCHAIN_ITEM'. Export VAULT_TOKEN, then run this again."
export VAULT_TOKEN
vault token lookup >/dev/null 2>&1 \
  || die "the Vault token is invalid, or Vault is sealed. Run scripts/pet-secrets doctor."
echo "  reachable, and the token is valid"

TMP_ERR="$(mktemp)"
trap 'rm -f "$TMP_ERR"' EXIT
step "Reading the token from $SOURCE"
# A failed read must stop here: an empty value is not "absent".
ERR="$TMP_ERR"
VALUE="$(vault kv get -field="$SOURCE_FIELD" "$SOURCE" 2>"$ERR")" \
  || die "could not read $SOURCE $SOURCE_FIELD: $(head -c 200 "$ERR")"
[ -n "$VALUE" ] || die "$SOURCE has no $SOURCE_FIELD."
echo "  $SOURCE_FIELD: read (${#VALUE} characters)"

step "Reading $TARGET"
# `vault kv get` exits 2 for an absent path and for a 403, so tell them apart by the message.
VERSION=0
HAVE=""
if OUT="$(vault kv get -format=json "$TARGET" 2>&1)"; then
  DATA="$(printf '%s' "$OUT" | jq -r '.data.data // empty')"
  [ -n "$DATA" ] || die "the current version of $TARGET is soft-deleted. Undelete or destroy it, then run this again."
  VERSION="$(printf '%s' "$OUT" | jq -r '.data.metadata.version')"
  HAVE="$(printf '%s' "$OUT" | jq -r --arg f "$TARGET_FIELD" '.data.data[$f] // empty')"
  if [ -n "$HAVE" ]; then STATE="set (${#HAVE} characters)"; else STATE=absent; fi
  echo "  present at version $VERSION; $TARGET_FIELD: $STATE"
elif META="$(vault kv metadata get "$TARGET" 2>&1)"; then
  die "this token sees $TARGET but cannot read its data. Check the policy."
elif printf '%s' "$META" | grep -q '^No value found at '; then
  echo "  absent: version 0"
else
  die "could not read $TARGET: $(printf '%s' "$META" | head -c 200)"
fi

if [ -n "$HAVE" ] && [ "$ROTATE" = 0 ]; then
  if [ "$HAVE" = "$VALUE" ]; then
    echo "  already matches $SOURCE. Nothing to do."
  else
    echo "  $TARGET_FIELD differs from $SOURCE. Run with --rotate to copy it."
  fi
  exit 0
fi

step "Writing $TARGET"
TMP="$(mktemp -d)"
trap 'rm -rf "$TMP" "$TMP_ERR"' EXIT
# The other fields of the record survive: read them, set one, write the lot with check-and-set.
if [ "$VERSION" = 0 ]; then
  V="$VALUE" jq -n --arg f "$TARGET_FIELD" '{($f): env.V}' > "$TMP/data.json"
  vault kv put -cas=0 "$TARGET" @"$TMP/data.json" >/dev/null
else
  printf '%s' "$OUT" | V="$VALUE" jq --arg f "$TARGET_FIELD" '.data.data + {($f): env.V}' > "$TMP/data.json"
  vault kv put -cas="$VERSION" "$TARGET" @"$TMP/data.json" >/dev/null
fi

step "Reading it back"
GOT="$(vault kv get -field="$TARGET_FIELD" "$TARGET" 2>/dev/null || true)"
[ "$GOT" = "$VALUE" ] || die "wrote $TARGET but the $TARGET_FIELD read back does not match."
echo "  $TARGET_FIELD: stored (${#GOT} characters), matches $SOURCE"
if [ "$VERSION" != 0 ]; then
  while IFS= read -r f; do
    vault kv get -field="$f" "$TARGET" >/dev/null 2>&1 || die "field $f was lost in the write."
  done < <(printf '%s' "$OUT" | jq -r '.data.data | keys[]')
  echo "  every earlier field is still there"
fi
echo
echo "  Next: dispatch deploy-metrics.yml and deploy-lab-watchdog.yml (needs the vault-config apply first)."
