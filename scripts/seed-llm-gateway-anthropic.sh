#!/usr/bin/env bash
# seed-llm-gateway-anthropic.sh: place the hosted Anthropic key and the gateway's Vault login, so
# llm-gateway on 237 can turn its Anthropic lanes on (llm-gateway#5). Pedro runs it on the Mac.
#
# WHAT IT WRITES
#   kv/services/anthropic     api_key          the key you paste when asked (never an argument, never echoed)
#   kv/services/llm-gateway   vault_role_id    the AppRole `llm-gateway`, which can read ONLY kv/services/anthropic
#                             vault_secret_id  a fresh secret_id, good for var.approle_secret_id_ttl
#
# WHY. The gateway reads the key from Vault itself at run time, so the nightly seal and a key
# rotation need no redeploy. The deploy (pete-bot's deploy.yml or scripts/deploy-pete-bot.sh) renders the
# role id and secret id into two files on 237 and switches the flag on when it finds both. Until then
# the gateway runs its local Ollama lane only, as before.
#
# THE ORDER, on a first seed and on a rotation:
#   1. vault-config applied from the Mac (apply-vault-config.sh): creates the policy and the AppRole.
#   2. scripts/seed-llm-gateway.sh, which creates kv/services/llm-gateway and its ask_token.
#   3. this script.
#   4. a deploy of pete-bot (a merge to its main, or scripts/deploy-pete-bot.sh).
# This script refuses to run out of order, and it never prints a key, a role id or a secret id.
#
# BEFORE YOU PASTE A KEY. In the Anthropic Console, link the organization that holds your $100 monthly
# credits, make a workspace for the lab with a $100 spend limit, and create the key in that workspace.
# The credits expire each billing cycle and do not roll over.
#
#   Vault token: $VAULT_TOKEN, else the macOS Keychain item $VAULT_TOKEN_KEYCHAIN_ITEM.
#
# Usage:
#   ./scripts/seed-llm-gateway-anthropic.sh              # the key and a fresh login
#   ./scripts/seed-llm-gateway-anthropic.sh --login-only # a fresh secret_id, keep the stored key
#   ./scripts/seed-llm-gateway-anthropic.sh --key-only   # replace the key, keep the login
set -euo pipefail
umask 077

DO_KEY=1
DO_LOGIN=1
for arg in "$@"; do
  case "$arg" in
    --login-only) DO_KEY=0 ;;
    --key-only) DO_LOGIN=0 ;;
    -h|--help) sed -n '2,32p' "$0"; exit 0 ;;
    *) printf 'unknown argument: %s\n' "$arg" >&2; exit 2 ;;
  esac
done
[ "$DO_KEY" = 1 ] || [ "$DO_LOGIN" = 1 ] || { printf 'nothing to do\n' >&2; exit 2; }

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
KEY_PATH="kv/services/anthropic"
GW_PATH="kv/services/llm-gateway"
ROLE="llm-gateway"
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

step "Check the order"
# The AppRole exists only after vault-config has applied. A failed read here is not proof of absence, so the
# message names both causes.
ROLE_ID="$(vault read -field=role_id "auth/approle/role/$ROLE/role-id" 2>/dev/null || true)"
[ -n "$ROLE_ID" ] \
  || die "AppRole '$ROLE' is not readable. Apply vault-config from the Mac first (scripts/apply-vault-config.sh), or check the token."
echo "  AppRole $ROLE: present"
# The gateway's bearer must exist: the deploy installs the gateway only when ask_token is seeded.
vault kv get -field=ask_token "$GW_PATH" >/dev/null 2>&1 \
  || die "$GW_PATH has no ask_token. Run scripts/seed-llm-gateway.sh first."
echo "  $GW_PATH: ask_token present"

if [ "$DO_KEY" = 1 ]; then
  step "The Anthropic key"
  [ -t 0 ] || die "the key is read from the terminal. Run this in a terminal, not a pipe."
  printf '  Paste the key for the lab workspace (nothing shows as you paste), then press Return: '
  read -rs KEY
  printf '\n'
  case "$KEY" in sk-ant-*) ;; *) die "that does not start with sk-ant-. Nothing was written." ;; esac
  [ "${#KEY}" -ge 40 ] || die "that key is too short (${#KEY} characters). Nothing was written."
  # key=- reads the value from stdin, so it never reaches argv.
  printf '%s' "$KEY" | vault kv put "$KEY_PATH" api_key=- >/dev/null || die "vault kv put failed for $KEY_PATH."
  GOT="$(vault kv get -field=api_key "$KEY_PATH")" || die "the read-back of $KEY_PATH failed."
  [ "$GOT" = "$KEY" ] || die "the read-back of $KEY_PATH does not match the write."
  echo "  api_key: ${#KEY} characters written and read back"
  unset KEY GOT
fi

if [ "$DO_LOGIN" = 1 ]; then
  step "The gateway's login"
  SECRET_ID="$(vault write -f -field=secret_id "auth/approle/role/$ROLE/secret-id")" || die "could not mint a secret_id."
  [ -n "$SECRET_ID" ] || die "Vault returned an empty secret_id."
  # The JSON goes to patch on stdin, so neither value reaches argv. Patch keeps ask_token.
  ROLE_ID="$ROLE_ID" SECRET_ID="$SECRET_ID" python3 -c '
import json, os
print(json.dumps({"vault_role_id": os.environ["ROLE_ID"], "vault_secret_id": os.environ["SECRET_ID"]}))' \
    | vault kv patch "$GW_PATH" - >/dev/null || die "vault kv patch failed for $GW_PATH."
  GOT_ID="$(vault kv get -field=vault_role_id "$GW_PATH")" || die "the read-back of vault_role_id failed."
  GOT_SECRET="$(vault kv get -field=vault_secret_id "$GW_PATH")" || die "the read-back of vault_secret_id failed."
  [ "$GOT_ID" = "$ROLE_ID" ] && [ "$GOT_SECRET" = "$SECRET_ID" ] || die "the read-back of $GW_PATH does not match the write."
  echo "  vault_role_id: ${#GOT_ID} characters; vault_secret_id: ${#GOT_SECRET} characters; both read back"
  vault kv get -field=ask_token "$GW_PATH" >/dev/null || die "ask_token is gone from $GW_PATH after the patch."
  echo "  ask_token: still present"
  unset SECRET_ID GOT_ID GOT_SECRET
fi

step "Done"
cat <<'NOTE'
  Next: deploy pete-bot (a merge to its main, or scripts/deploy-pete-bot.sh).
  Proof, a minute after the deploy: Loki, {job="llm-gateway", event="link_status"}, shows
  anthropic.key "loaded" and anthropic.connected true. Until then the key state reads vault_denied or
  secret_missing, which names what is still missing. Nothing hosted runs while the key is not loaded.
NOTE
