#!/usr/bin/env bash
# seed-llm-gateway-coder.sh — mint the Qwen Code CLI's bearer for the llm-gateway's POST /v1/chat/completions
# and store it in kv/services/llm-gateway-coder as token (PET-1082, CHG-0002).
#
# WHY. Cortex (thalamus#14) serves an OpenAI-shaped coder route with its own per-caller bearer. Without this key
# the deploy leaves LLM_CODER_TOKENS unset and the route refuses every request.
#
# WHY ITS OWN PATH. kv/services/llm-gateway also holds ask_token and the gateway's Vault login. The coder bearer lives
# apart, so the Mac and laptop side can read it through the mac-llm-gateway-coder policy without reaching those.
# The path holds one field, so a first run writes it whole and a rotation puts a new value over it.
#
# WHY IT KEEPS A PRESENT KEY. A rerun reads first and keeps the stored token, so it never rotates one by accident.
# --rotate replaces it.
#
# Vault token: $VAULT_TOKEN. This script never prompts for it and never prints the bearer.
#
# Usage:
#   ./scripts/seed-llm-gateway-coder.sh            # mint one when absent, else keep it
#   ./scripts/seed-llm-gateway-coder.sh --rotate   # replace it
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
PATH_KV="kv/services/llm-gateway-coder"
KEY="token"
MAIN_KV="kv/services/llm-gateway"
export VAULT_ADDR="${VAULT_ADDR:-https://192.168.50.223:8200}"
export VAULT_CACERT="${VAULT_CACERT:-$REPO_ROOT/environments/homelab/vault-ca.crt}"

die(){ printf '\033[1;31mABORT: %s\033[0m\n' "$*" >&2; exit 1; }
for t in vault python3; do command -v "$t" >/dev/null || die "$t not in PATH."; done
[ -n "${VAULT_TOKEN:-}" ] || die "no VAULT_TOKEN. Export a tagged token from scripts/mint-root-change-token.sh, then run this again."
vault token lookup >/dev/null 2>&1 || die "the Vault token is invalid, or Vault is sealed. Run scripts/pet-secrets doctor."

# The value reaches python through the environment, never argv.
field(){ SNAPSHOT="$SNAPSHOT" python3 -c '
import json, os, sys
try:
    d = json.loads(os.environ["SNAPSHOT"])["data"]["data"]
except Exception:
    d = {}
print(d.get(sys.argv[1], ""))' "$1"; }

# Only Vault's "No value found" proves absence. Any other failure stops before a write.
read_path(){
  local out err
  if out="$(vault kv get -format=json "$1" 2>/dev/null)"; then printf '%s' "$out"; return 0; fi
  err="$(vault kv get "$1" 2>&1 >/dev/null || true)"
  case "$err" in
    "No value found at "*) return 0 ;;
    *) die "Vault failed the read of $1, so nothing was written: $(printf '%s' "$err" | tr -s '\n' ' ' | cut -c1-200)" ;;
  esac
}

SNAPSHOT="$(read_path "$PATH_KV")"
CURRENT=""
[ -z "$SNAPSHOT" ] || CURRENT="$(field "$KEY")"
if [ -n "$CURRENT" ] && [ "$ROTATE" = "0" ]; then
  echo "  $KEY: present, ${#CURRENT} characters. Kept (--rotate replaces it)."
  exit 0
fi

# The token must differ from every other bearer on the path and from the ones the play compares.
OTHERS="$(SNAPSHOT="$(read_path "$MAIN_KV")" field ask_token)"
for p in kv/services/pete-bot:alert_bearer_token kv/services/pete-bot:notify_bearer_token kv/services/lab-agent:ask_token; do
  s="$(read_path "${p%%:*}")"
  [ -z "$s" ] || OTHERS="$OTHERS $(SNAPSHOT="$s" field "${p##*:}")"
done
NEW="$(python3 -c 'import secrets; print(secrets.token_urlsafe(32))')"
case " $OTHERS " in *" $NEW "*) die "the minted token repeats a stored one. Run this again." ;; esac
printf '%s' "$NEW" | vault kv put "$PATH_KV" "$KEY=-" >/dev/null || die "vault kv put failed for $PATH_KV."

# Read back what was written, and compare lengths only.
BACK="$(SNAPSHOT="$(read_path "$PATH_KV")" field "$KEY")"
[ "${#BACK}" = "${#NEW}" ] && [ "$BACK" = "$NEW" ] || die "read-back of $KEY did not match what was written."
echo "  $KEY: written and read back, ${#BACK} characters. Deploy pete-bot to render it into the gateway."
