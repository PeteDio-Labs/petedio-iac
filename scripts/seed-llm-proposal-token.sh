#!/usr/bin/env bash
# seed-llm-proposal-token.sh: place the bearers that open Thalamus's POST /v1/proposals, one for n8n
# (CHG-0031, PET-1272) and one for lab-agent's planner check (PET-1321). Pedro runs it on the Mac.
#
# WHAT IT WRITES
#   kv/services/llm-gateway   proposal_tokens   n8n=<token>,lab=<token>, generated here, never printed
# A rerun keeps the stored tokens and adds a missing one. --rotate replaces both; deploy pete-bot and
# update n8n right after.
# --copy puts n8n's header value "Bearer <token>" on the clipboard, to paste into the n8n credential.
#
# THE ORDER
#   0. the petedio-iac change for PET-1321 is on main: an older play refuses two pairs and fails the deploy.
#   1. this script (kv/services/llm-gateway must exist: scripts/seed-llm-gateway.sh).
#   2. a deploy of pete-bot, which renders the tokens into llm-gateway's and lab-agent's env.
#
#   Vault token: $VAULT_TOKEN, else (with VAULT_ALLOW_KEYCHAIN_ROOT=1) the macOS Keychain.
#
# Usage: ./scripts/seed-llm-proposal-token.sh [--rotate] [--copy]
set -euo pipefail
umask 077

ROTATE=0
COPY=0
for arg in "$@"; do
  case "$arg" in
    --rotate) ROTATE=1 ;;
    --copy) COPY=1 ;;
    -h|--help) sed -n '2,17p' "$0"; exit 0 ;;
    *) printf 'unknown argument: %s\n' "$arg" >&2; exit 2 ;;
  esac
done

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
GW_PATH="kv/services/llm-gateway"
VAULT_TOKEN_KEYCHAIN_ITEM="${VAULT_TOKEN_KEYCHAIN_ITEM:-vault-root-token}"
export VAULT_ADDR="${VAULT_ADDR:-https://192.168.50.223:8200}"
export VAULT_CACERT="${VAULT_CACERT:-$REPO_ROOT/environments/homelab/vault-ca.crt}"

step(){ printf '\n\033[1;36m== %s ==\033[0m\n' "$*"; }
die(){ printf '\033[1;31mABORT: %s\033[0m\n' "$*" >&2; exit 1; }
for t in vault python3; do command -v "$t" >/dev/null || die "$t not in PATH."; done
if [ "$COPY" = 1 ]; then command -v pbcopy >/dev/null || die "--copy needs pbcopy (macOS)."; fi

step "Vault"
if [ -z "${VAULT_TOKEN:-}" ] && command -v security >/dev/null && [ "${VAULT_ALLOW_KEYCHAIN_ROOT:-}" = 1 ]; then
  VAULT_TOKEN="$(security find-generic-password -s "$VAULT_TOKEN_KEYCHAIN_ITEM" -w 2>/dev/null || true)"
fi
[ -n "${VAULT_TOKEN:-}" ] || die "no VAULT_TOKEN. Export a tagged token from scripts/mint-root-change-token.sh, then run this again."
export VAULT_TOKEN
vault token lookup >/dev/null 2>&1 || die "the Vault token is invalid, or Vault is sealed. Run scripts/pet-secrets doctor."
# One read of the whole path: a failed read stops here, so it can never look like an absent token.
SNAPSHOT="$(vault kv get -format=json "$GW_PATH" 2>/dev/null)" || die "cannot read $GW_PATH. Run scripts/seed-llm-gateway.sh first, or check the token."
field(){ SNAPSHOT="$SNAPSHOT" python3 -c '
import json, os, sys
print((json.loads(os.environ["SNAPSHOT"])["data"]["data"] or {}).get(sys.argv[1], ""))' "$1"; }
[ -n "$(field ask_token)" ] || die "$GW_PATH has no ask_token. Run scripts/seed-llm-gateway.sh first."
echo "  $GW_PATH: ask_token present"

step "The tokens"
OLD="$(field proposal_tokens)"
PAIR=""
if [ "$ROTATE" = 0 ]; then PAIR="$OLD"; fi
case "$PAIR" in ''|n8n=?*) ;; *) die "proposal_tokens does not start with n8n=. Run with --rotate to replace it." ;; esac
new_token(){ python3 -c 'import secrets, string; print("".join(secrets.choice(string.ascii_letters + string.digits) for _ in range(48)))'; }
[ -n "$PAIR" ] || PAIR="n8n=$(new_token)"
case ",$PAIR" in *,lab=?*) ;; *) PAIR="$PAIR,lab=$(new_token)" ;; esac
if [ "$PAIR" != "$OLD" ]; then
  # The JSON goes to patch on stdin, so the value never reaches argv. Patch keeps the other fields.
  PAIR="$PAIR" python3 -c 'import json, os; print(json.dumps({"proposal_tokens": os.environ["PAIR"]}))' \
    | vault kv patch "$GW_PATH" - >/dev/null || die "vault kv patch failed for $GW_PATH."
  [ "$(vault kv get -field=proposal_tokens "$GW_PATH")" = "$PAIR" ] || die "the read-back of proposal_tokens does not match the write."
  vault kv get -field=ask_token "$GW_PATH" >/dev/null || die "ask_token is gone from $GW_PATH after the patch."
  echo "  written and read back (${#PAIR} characters)"
else
  echo "  reusing the stored ones (${#PAIR} characters)"
fi

if [ "$COPY" = 1 ]; then
  N8N="${PAIR%%,*}"
  printf 'Bearer %s' "${N8N#n8n=}" | pbcopy
  echo "  clipboard holds the header value; paste it into n8n, then copy something else"
fi
unset PAIR OLD N8N SNAPSHOT
step "Done"
echo "  Next: deploy pete-bot so llm-gateway and lab-agent read proposal_tokens."
