#!/usr/bin/env bash
# seed-synapse-bot-token.sh — place the Discord bot token of the "Synapse" app in Vault.
#
#   kv/services/synapse-bot   bot_token
#
# WHY. Synapse is the Discord app that carries Claude's messages to Pedro (CHG-0014, PET-1004).
# Reflex's hub can post through it by way of the `Poster` seam. The app's token has one home: this
# path. Nothing reads it until the hub change that uses it ships, so seeding first is safe.
#
# WHERE THE TOKEN COMES FROM. Pedro resets it in the Discord Developer Portal (Bot, Reset Token) and
# pipes it in. The script never prompts and never echoes. It takes the token from $SYNAPSE_BOT_TOKEN
# or from stdin when stdin is not a terminal:
#
#   pbpaste | ./scripts/seed-synapse-bot-token.sh
#
# Clear the clipboard afterwards. Nobody pastes the token into a chat, a comment or a file.
#
# It prints lengths and field names, never the value. The value moves through a 0700 temp dir and
# Vault's stdin, never argv. It creates the path with check-and-set 0 and keeps the other fields.
# Without --rotate, a present token stays. With --rotate, the new token replaces it (the old one is
# dead the moment Pedro resets it in the portal, so rotate right after a reset).
#
#   Vault token: $VAULT_TOKEN, else the macOS Keychain item $VAULT_TOKEN_KEYCHAIN_ITEM
#   (PET-1060: set VAULT_ALLOW_KEYCHAIN_ROOT=1, or use a token from scripts/mint-root-change-token.sh).
#
# Usage:
#   pbpaste | ./scripts/seed-synapse-bot-token.sh [--rotate]
set -euo pipefail
# A trace would print the token: turn it off, and drop an inherited trace file descriptor.
set +x
unset BASH_XTRACEFD
umask 077

ROTATE=0
case "${1:-}" in
  "") ;;
  --rotate) ROTATE=1 ;;
  -h|--help) sed -n '2,25p' "$0"; exit 0 ;;
  *) printf 'unknown argument: %s\n' "$1" >&2; exit 2 ;;
esac

SCRIPT_DIR="$(cd "${BASH_SOURCE[0]%/*}" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
TARGET=kv/services/synapse-bot
TARGET_FIELD=bot_token
VAULT_TOKEN_KEYCHAIN_ITEM="${VAULT_TOKEN_KEYCHAIN_ITEM:-vault-root-token}"

export VAULT_ADDR="${VAULT_ADDR:-https://192.168.50.223:8200}"
export VAULT_CACERT="${VAULT_CACERT:-$REPO_ROOT/environments/homelab/vault-ca.crt}"

step(){ printf '\n\033[1;36m== %s ==\033[0m\n' "$*"; }
die(){ printf '\033[1;31mABORT: %s\033[0m\n' "$*" >&2; exit 1; }

for t in vault jq; do command -v "$t" >/dev/null || die "$t not in PATH."; done

step "The bot token"
VALUE="${SYNAPSE_BOT_TOKEN:-}"
unset SYNAPSE_BOT_TOKEN
if [ -z "$VALUE" ]; then
  [ ! -t 0 ] || die "no token. Pipe it in: pbpaste | $0   (the script never prompts and never echoes)."
  VALUE="$(head -c 400)"
fi
# Strip one trailing newline and nothing else, then check the shape without printing any of it.
VALUE="${VALUE%$'\n'}"
VALUE="${VALUE%$'\r'}"
case "$VALUE" in *[[:space:]]*|"") die "the token holds whitespace or is empty. Copy only the token." ;; esac
[ "${#VALUE}" -ge 50 ] && [ "${#VALUE}" -le 200 ] || die "the token is ${#VALUE} characters. A Discord bot token is about 70."
[ "$(printf '%s' "$VALUE" | tr -cd '.' | wc -c | tr -d ' ')" = 2 ] || die "the token does not have the three dot-separated parts of a Discord bot token."
echo "  read ${#VALUE} characters, three parts"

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

step "Reading $TARGET"
# `vault kv get` exits 2 for an absent path and for a 403, so tell them apart by the message.
VERSION=0
HAVE=""
OUT=""
ERR_FILE="$(mktemp)"
trap 'rm -f "$ERR_FILE"' EXIT
if OUT="$(vault kv get -format=json "$TARGET" 2>"$ERR_FILE")"; then
  DATA="$(printf '%s' "$OUT" | jq -r '.data.data // empty')"
  DELETED="$(printf '%s' "$OUT" | jq -r '.data.metadata.deletion_time // ""')"
  [ -n "$DATA" ] && [ -z "$DELETED" ] || die "the current version of $TARGET is soft-deleted. Undelete or destroy it, then run this again."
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
    echo "  the stored token already matches. Nothing to do."
  else
    echo "  a different token is stored. Run with --rotate to replace it."
    exit 3
  fi
  exit 0
fi
if [ -n "$HAVE" ] && [ "$HAVE" = "$VALUE" ]; then
  die "--rotate was given but this is the stored token. Reset it in the portal first."
fi

step "Writing $TARGET"
TMP="$(mktemp -d)"
trap 'rm -rf "$TMP" "$ERR_FILE"' EXIT
# The other fields of the record survive: read them, set one, write the lot with check-and-set.
if [ "$VERSION" = 0 ]; then
  V="$VALUE" jq -n --arg f "$TARGET_FIELD" '{($f): env.V}' > "$TMP/data.json"
  vault kv put -cas=0 "$TARGET" @"$TMP/data.json" >/dev/null 2>"$ERR_FILE" \
    || die "the write was refused (another writer may have created $TARGET after the read). Run this again."
else
  printf '%s' "$OUT" | V="$VALUE" jq --arg f "$TARGET_FIELD" '.data.data + {($f): env.V}' > "$TMP/data.json"
  vault kv put -cas="$VERSION" "$TARGET" @"$TMP/data.json" >/dev/null 2>"$ERR_FILE" \
    || die "the write was refused (another writer may have changed $TARGET after the read). Run this again."
fi

step "Reading it back"
GOT="$(vault kv get -field="$TARGET_FIELD" "$TARGET" 2>/dev/null || true)"
[ "$GOT" = "$VALUE" ] || die "wrote $TARGET but the $TARGET_FIELD read back does not match."
echo "  $TARGET_FIELD: stored (${#GOT} characters), matches what was read"
if [ "$VERSION" != 0 ]; then
  NOW="$(vault kv get -format=json "$TARGET" 2>/dev/null)" || die "could not read $TARGET back."
  # Every earlier field, other than the token, must hold the value it had.
  printf '%s\n%s' "$OUT" "$NOW" | jq -es --arg f "$TARGET_FIELD" \
    '(.[0].data.data | del(.[$f])) as $a | (.[1].data.data | del(.[$f])) as $b | $a == $b' >/dev/null \
    || die "an earlier field was lost or changed in the write."
  echo "  every earlier field is still there"
fi
echo
echo "  Next: clear the clipboard. Nothing reads this path until the hub change that sends through Synapse ships."
