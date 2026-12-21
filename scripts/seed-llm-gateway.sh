#!/usr/bin/env bash
# seed-llm-gateway.sh — mint the bearer for the llm-gateway (PeteDio-Labs/thalamus) and store it in
# kv/services/llm-gateway as ask_token (PET-964).
#
# WHY. lab-agent sends its model calls to the gateway on loopback with this bearer, and the
# gateway queues and audits them. Until it is seeded the play installs nothing and lab-agent
# asks Ollama direct, as before.
#
# WHY ITS OWN TOKEN. The script refuses a value equal to pete-bot's alert or notify bearer
# or to lab-agent's ask token, and the play refuses the same.
#
# WHY PATCH ON A ROTATION. The path also holds vault_role_id and vault_secret_id once
# seed-llm-gateway-anthropic.sh has run, so a rotation patches ask_token and keeps them. A first seed
# finds no path and writes it whole. The read-back checks the write.
#
# THE ORDER, on a first seed and on a rotation:
#   1. vault-config applied from the Mac (apply-vault-config.sh), which lets pete-bot-cd read the path
#   2. this script
#   3. deploy pete-bot: a merge to its main, or scripts/deploy-pete-bot.sh. One deploy installs
#      the gateway and renders the new value for lab-agent.
#
#   Vault token: $VAULT_TOKEN, else the macOS Keychain item $VAULT_TOKEN_KEYCHAIN_ITEM.
#   This script never prompts for it, and it never prints the bearer.
#
# Usage:
#   ./scripts/seed-llm-gateway.sh            # mint one when absent, else keep it
#   ./scripts/seed-llm-gateway.sh --rotate   # replace it
set -euo pipefail
umask 077

ROTATE=0
for arg in "$@"; do
  case "$arg" in
    --rotate) ROTATE=1 ;;
    -h|--help) sed -n '2,24p' "$0"; exit 0 ;;
    *) printf 'unknown argument: %s\n' "$arg" >&2; exit 2 ;;
  esac
done

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
PATH_KV="kv/services/llm-gateway"
VAULT_TOKEN_KEYCHAIN_ITEM="${VAULT_TOKEN_KEYCHAIN_ITEM:-vault-root-token}"

export VAULT_ADDR="${VAULT_ADDR:-https://192.168.50.223:8200}"
export VAULT_CACERT="${VAULT_CACERT:-$REPO_ROOT/environments/homelab/vault-ca.crt}"

step(){ printf '\n\033[1;36m== %s ==\033[0m\n' "$*"; }
die(){ printf '\033[1;31mABORT: %s\033[0m\n' "$*" >&2; exit 1; }

for t in vault python3; do command -v "$t" >/dev/null || die "$t not in PATH."; done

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

# field NAME, from the JSON in $SNAPSHOT. The value reaches python through the environment,
# never argv, and returns on stdout into a variable. Nothing here prints it.
field(){ SNAPSHOT="$SNAPSHOT" python3 -c '
import json, os, sys
try:
    d = json.loads(os.environ["SNAPSHOT"])["data"]["data"]
except Exception:
    d = {}
print(d.get(sys.argv[1], ""))' "$1"; }

# read_path PATH prints the path's JSON, or nothing when Vault says it is absent. Only Vault's
# "No value found" proves absence. A 403, a timeout or a sealed Vault stops the script before any write,
# so a failed read can never look like "not seeded" and rotate a stored token.
read_path(){
  local path="$1" out err
  if out="$(vault kv get -format=json "$path" 2>/dev/null)"; then printf '%s' "$out"; return 0; fi
  err="$(vault kv get "$path" 2>&1 >/dev/null || true)"
  case "$err" in
    "No value found at "*) return 0 ;;
    *) die "Vault failed the read of $path, so nothing was written: $(printf '%s' "$err" | tr -s '\n' ' ' | cut -c1-200)" ;;
  esac
}
other(){ local out; out="$(read_path "$1")" || exit 1; [ -z "$out" ] || SNAPSHOT="$out" field "$2"; }

# The tokens this one must differ from. A path that is absent reads as empty.
ALERT="$(other kv/services/pete-bot alert_bearer_token)" || exit 1
NOTIFY="$(other kv/services/pete-bot notify_bearer_token)" || exit 1
LAB="$(other kv/services/lab-agent ask_token)" || exit 1

step "Read $PATH_KV"
SNAPSHOT="$(read_path "$PATH_KV")" || exit 1
CURRENT=""
[ -z "$SNAPSHOT" ] || CURRENT="$(field ask_token)"

if [ -n "$CURRENT" ] && [ "$ROTATE" = "0" ]; then
  [ "$CURRENT" != "$ALERT" ] && [ "$CURRENT" != "$NOTIFY" ] && [ "$CURRENT" != "$LAB" ] \
    || die "ask_token equals another route's bearer. Run this script with --rotate."
  echo "  ask_token: present, ${#CURRENT} characters. Kept (--rotate replaces it)."
  unset CURRENT ALERT NOTIFY LAB SNAPSHOT
  exit 0
fi

step "Mint and write ask_token"
NEW="$(python3 -c 'import secrets; print(secrets.token_urlsafe(32))')"
[ "$NEW" != "$ALERT" ] && [ "$NEW" != "$NOTIFY" ] && [ "$NEW" != "$LAB" ] && [ "$NEW" != "$CURRENT" ] \
  || die "the minted token repeats a stored one. Run this again."
# key=- reads the value from stdin, so it never reaches argv.
if [ -z "$SNAPSHOT" ]; then
  printf '%s' "$NEW" | vault kv put "$PATH_KV" ask_token=- >/dev/null || die "vault kv put failed for $PATH_KV."
else
  # The path exists and may hold vault_role_id and vault_secret_id, so patch keeps them.
  printf '%s' "$NEW" | vault kv patch "$PATH_KV" ask_token=- >/dev/null || die "vault kv patch failed for $PATH_KV."
fi

step "Verify, by reading it back"
SNAPSHOT="$(vault kv get -format=json "$PATH_KV")"
[ "$(field ask_token)" = "$NEW" ] || die "the read-back does not match the write."
echo "  ask_token: ${#NEW} characters, not the alert, notify or lab-agent bearer"
unset NEW CURRENT ALERT NOTIFY LAB SNAPSHOT

step "Done"
cat <<'NOTE'
  Next: deploy pete-bot (a merge to its main, or scripts/deploy-pete-bot.sh).
  Proof: `journalctl -u llm-gateway` on 237 shows llm_call lines with caller lab-agent after a /lab question.
NOTE
