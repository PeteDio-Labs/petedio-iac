#!/usr/bin/env bash
# seed-llm-image-token.sh: mint the bearer the llm-gateway sends to the image shim on the laptop (PET-1209, CHG-0002).
# Pedro runs it, or the Mac on his word.
#
# WHAT IT WRITES
#   kv/services/llm-gateway   image_token
# It patches that one field and keeps every other field. It keeps a present token unless you pass --rotate.
# It never prints the token. The shim on the laptop needs the same value as SHIM_TOKEN.
# THEN deploy pete-bot: the gateway reads the field and turns POST /v1/images/generations on.
#
# Vault token: $VAULT_TOKEN, a tagged token from scripts/mint-root-change-token.sh.
#
# Usage:
#   ./scripts/seed-llm-image-token.sh            # mint one when absent, else keep it
#   ./scripts/seed-llm-image-token.sh --rotate   # replace it
set -euo pipefail
umask 077

ROTATE=0
for arg in "$@"; do
  case "$arg" in
    --rotate) ROTATE=1 ;;
    -h|--help) sed -n '2,17p' "$0"; exit 0 ;;
    *) printf 'unknown argument: %s\n' "$arg" >&2; exit 2 ;;
  esac
done

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
PATH_KV="kv/services/llm-gateway"
export VAULT_ADDR="${VAULT_ADDR:-https://192.168.50.223:8200}"
export VAULT_CACERT="${VAULT_CACERT:-$REPO_ROOT/environments/homelab/vault-ca.crt}"

die(){ printf '\033[1;31mABORT: %s\033[0m\n' "$*" >&2; exit 1; }
for t in vault openssl python3; do command -v "$t" >/dev/null || die "$t not in PATH."; done
[ -n "${VAULT_TOKEN:-}" ] || die "no VAULT_TOKEN. Export a tagged token from scripts/mint-root-change-token.sh, then run this again."
vault token lookup >/dev/null 2>&1 || die "the Vault token is invalid, or Vault is sealed. Run scripts/pet-secrets doctor."

# One read of the whole path. A failed read stops the script, so it never mistakes an error for an absent field.
SNAP="$(vault kv get -format=json "$PATH_KV")" || die "Vault failed the read of $PATH_KV, so nothing was written. Run scripts/seed-llm-gateway.sh first if the path does not exist."
read_field(){ SNAP="$1" python3 -c 'import json, os; print(json.loads(os.environ["SNAP"])["data"]["data"].get("image_token", ""))'; }
CURRENT="$(read_field "$SNAP")" || die "the read of $PATH_KV was not readable JSON, so nothing was written."
if [ -n "$CURRENT" ] && [ "$ROTATE" = 0 ]; then
  echo "  image_token: present, ${#CURRENT} characters. Kept (--rotate replaces it)."
  exit 0
fi
NEW="$(openssl rand -hex 32)"
# The token goes on stdin, so it never reaches argv.
printf '%s' "$NEW" | vault kv patch "$PATH_KV" image_token=- >/dev/null || die "vault kv patch failed for $PATH_KV."
BACK="$(read_field "$(vault kv get -format=json "$PATH_KV")")"
[ "$BACK" = "$NEW" ] || die "read-back of image_token did not match what was written."
echo "  image_token: written and read back, ${#BACK} characters."
echo "Next: give the laptop shim the same value, then deploy pete-bot."
