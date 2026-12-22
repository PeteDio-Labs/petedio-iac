#!/usr/bin/env bash
# move-recall-ask-token.sh: move Recall's /v1/ask bearer to the path its deploy reads, and remove the old copy
# (PET-1023). Pedro runs it once on the Mac. It mints no bearer and rotates nothing.
#
# WHAT IT DOES
#   1. copies kv/services/search-thalamus-ask (field token) to kv/services/search-thalamus (field ask_token),
#      keeping every other field there;
#   2. reads the copy back;
#   3. deletes kv/services/search-thalamus-ask with all its versions, only after the read-back matches.
# Safe to rerun: when the old path is gone and the new field exists, it says so and writes nothing.
#
# Usage:
#   VAULT_ALLOW_KEYCHAIN_ROOT=1 ./scripts/move-recall-ask-token.sh
#     reads the root token from the macOS Keychain and mints a 10-minute child tagged CHG-0013 PET-1255. It
#     revokes the child when it ends. No root window is declared, so vault-audit-watch pages the run as a
#     privileged write. That page is expected.
#   VAULT_TOKEN=<tagged token> ./scripts/move-recall-ask-token.sh
set -euo pipefail
set +x
umask 077

case "${1:-}" in
  "") ;;
  -h|--help) sed -n '2,18p' "$0"; exit 0 ;;
  *) printf 'unknown argument: %s\n' "$1" >&2; exit 2 ;;
esac

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
OLD_PATH="kv/services/search-thalamus-ask"
NEW_PATH="kv/services/search-thalamus"
export VAULT_ADDR="${VAULT_ADDR:-https://192.168.50.223:8200}"
export VAULT_CACERT="${VAULT_CACERT:-$SCRIPT_DIR/../environments/homelab/vault-ca.crt}"

die(){ printf 'ABORT: %s\n' "$*" >&2; exit 1; }
command -v vault >/dev/null || die "vault not in PATH."

if [ -z "${VAULT_TOKEN:-}" ] && [ "${VAULT_ALLOW_KEYCHAIN_ROOT:-}" = 1 ]; then
  ROOT="$(security find-generic-password -s "${VAULT_TOKEN_KEYCHAIN_ITEM:-vault-root-token}" -w)" || die "no root token in the Keychain."
  VAULT_TOKEN="$ROOT" bash "$SCRIPT_DIR/mint-root-change-token.sh" CHG-0013 PET-1255 10m || die "could not mint the tagged token."
  unset ROOT
  CHILD_FILE="${ROOT_CHANGE_TOKEN_FILE:-$HOME/.vault-token-root-change}"
  VAULT_TOKEN="$(cat "$CHILD_FILE")"
  trap 'vault token revoke -self >/dev/null 2>&1 || true; rm -f "$CHILD_FILE"' EXIT
fi
[ -n "${VAULT_TOKEN:-}" ] || die "no VAULT_TOKEN. Run with VAULT_ALLOW_KEYCHAIN_ROOT=1."
export VAULT_TOKEN

NAMES="$(vault kv list kv/services)" || die "could not list kv/services, so nothing was changed."
if ! printf '%s\n' "$NAMES" | grep -qx 'search-thalamus-ask'; then
  vault kv get -field=ask_token "$NEW_PATH" >/dev/null 2>&1 \
    || die "$OLD_PATH is absent and $NEW_PATH has no ask_token. Run scripts/seed-llm-caller-tokens.sh recall."
  echo "Already moved: $NEW_PATH has ask_token and $OLD_PATH is gone. Nothing written."
  exit 0
fi

TOK="$(vault kv get -field=token "$OLD_PATH")" || die "could not read $OLD_PATH, so nothing was changed."
[ -n "$TOK" ] || die "$OLD_PATH has an empty token, so nothing was changed."
# patch keeps the path's other fields. put -cas=0 only creates, so it can never replace an existing secret.
printf '%s' "$TOK" | vault kv patch "$NEW_PATH" ask_token=- >/dev/null 2>&1 \
  || printf '%s' "$TOK" | vault kv put -cas=0 "$NEW_PATH" ask_token=- >/dev/null \
  || die "could not write $NEW_PATH. $OLD_PATH is untouched."
[ "$(vault kv get -field=ask_token "$NEW_PATH")" = "$TOK" ] || die "the read-back of $NEW_PATH does not match. $OLD_PATH is untouched."
echo "$NEW_PATH ask_token: ${#TOK} characters, read back"
unset TOK

vault kv metadata delete "$OLD_PATH" >/dev/null || die "the token moved, but $OLD_PATH was not deleted. Run this again."
NAMES="$(vault kv list kv/services)" || die "the token moved, but the list after the delete failed."
if printf '%s\n' "$NAMES" | grep -qx 'search-thalamus-ask'; then die "$OLD_PATH is still listed."; fi
echo "Moved. $OLD_PATH is deleted."
