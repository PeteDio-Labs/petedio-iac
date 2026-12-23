#!/usr/bin/env bash
# seed-llm-door-tokens.sh: place one bearer per caller for the gateway's model doors (thalamus#16,
# PET-1075), so /v1/embeddings can switch on. Pedro runs it on the Mac.
#
# WHAT IT WRITES
#   kv/services/llm-gateway   door_tokens   name=token pairs, comma-separated, one per caller
# It adds the callers you name and keeps every caller already there. A caller that exists keeps its
# token unless you pass --rotate. It never prints a token.
#
# THE ORDER
#   1. scripts/seed-llm-gateway.sh has created kv/services/llm-gateway (this script refuses without it).
#   2. this script.
#   3. a deploy of pete-bot (scripts/deploy-pete-bot.sh, or a merge to its main once its deploy.yml passes door_tokens).
#   4. Recall's own token: Recall (petedio-search) needs the same value as THALAMUS_TOKEN in its own environment.
#      This script writes it to kv/services/search-thalamus as `token` when you name the caller `recall`.
#   5. The lab MCP's token (PET-1077): the caller `mcp-lab` also gets its own path, kv/services/llm-gateway-mcp-lab
#      (field `token`). Reflex's deploy reads that path instead of the whole door_tokens list, so pete-bot-cd
#      never reads another caller's bearer.
#
# Usage:
#   ./scripts/seed-llm-door-tokens.sh recall            # add the caller recall
#   ./scripts/seed-llm-door-tokens.sh --rotate recall   # replace recall's token
#
#   Vault token: $VAULT_TOKEN, else the macOS Keychain item when VAULT_ALLOW_KEYCHAIN_ROOT=1 (PET-1060).
set -euo pipefail
umask 077

ROTATE=0
CALLERS=()
for arg in "$@"; do
  case "$arg" in
    --rotate) ROTATE=1 ;;
    -h|--help) sed -n '2,26p' "$0"; exit 0 ;;
    -*) printf 'unknown argument: %s\n' "$arg" >&2; exit 2 ;;
    *) CALLERS+=("$arg") ;;
  esac
done
[ "${#CALLERS[@]}" -gt 0 ] || { printf 'name at least one caller, for example: recall\n' >&2; exit 2; }
for c in "${CALLERS[@]}"; do
  [[ "$c" =~ ^[a-z0-9][a-z0-9-]{0,39}$ ]] || { printf 'caller "%s" must match [a-z0-9-], 1-40 characters\n' "$c" >&2; exit 2; }
done

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
GW_PATH="kv/services/llm-gateway"
RECALL_PATH="kv/services/search-thalamus"
MCP_LAB_PATH="kv/services/llm-gateway-mcp-lab"
VAULT_TOKEN_KEYCHAIN_ITEM="${VAULT_TOKEN_KEYCHAIN_ITEM:-vault-root-token}"
export VAULT_ADDR="${VAULT_ADDR:-https://192.168.50.223:8200}"
export VAULT_CACERT="${VAULT_CACERT:-$REPO_ROOT/environments/homelab/vault-ca.crt}"

step(){ printf '\n\033[1;36m== %s ==\033[0m\n' "$*"; }
die(){ printf '\033[1;31mABORT: %s\033[0m\n' "$*" >&2; exit 1; }
for t in vault python3 openssl; do command -v "$t" >/dev/null || die "$t not in PATH."; done

step "Vault"
if [ -z "${VAULT_TOKEN:-}" ] && command -v security >/dev/null && [ "${VAULT_ALLOW_KEYCHAIN_ROOT:-}" = 1 ]; then
  VAULT_TOKEN="$(security find-generic-password -s "$VAULT_TOKEN_KEYCHAIN_ITEM" -w 2>/dev/null || true)"
fi
[ -n "${VAULT_TOKEN:-}" ] || die "no VAULT_TOKEN. Export a tagged token from scripts/mint-root-change-token.sh, then run this again."
export VAULT_TOKEN
vault token lookup >/dev/null 2>&1 || die "the Vault token is invalid, or Vault is sealed. Run scripts/pet-secrets doctor."
vault kv get -field=ask_token "$GW_PATH" >/dev/null 2>&1 || die "$GW_PATH has no ask_token. Run scripts/seed-llm-gateway.sh first."
echo "  reachable; $GW_PATH exists"

step "Merge the callers"
EXISTING="$(vault kv get -field=door_tokens "$GW_PATH" 2>/dev/null || true)"
# The merge runs in python with the values in the environment and on stdin, so no token reaches argv.
NEW="$(EXISTING="$EXISTING" ROTATE="$ROTATE" CALLERS="${CALLERS[*]}" python3 -c '
import os, secrets, string, sys
pairs = [p for p in os.environ["EXISTING"].split(",") if p]
d = dict(p.split("=", 1) for p in pairs)
alpha = string.ascii_letters + string.digits
made = []
for c in os.environ["CALLERS"].split():
    if c not in d or os.environ["ROTATE"] == "1":
        d[c] = "".join(secrets.choice(alpha) for _ in range(48))
        made.append(c)
sys.stderr.write("minted: " + (", ".join(made) or "none (all callers already had a token)") + "\n")
print(",".join(f"{k}={v}" for k, v in d.items()))')"
printf '%s' "$NEW" | vault kv patch "$GW_PATH" door_tokens=- >/dev/null || die "vault kv patch failed for $GW_PATH."
GOT="$(vault kv get -field=door_tokens "$GW_PATH")" || die "the read-back of door_tokens failed."
[ "$GOT" = "$NEW" ] || die "the read-back of door_tokens does not match the write."
vault kv get -field=ask_token "$GW_PATH" >/dev/null || die "ask_token is gone from $GW_PATH after the patch."
echo "  door_tokens: $(printf '%s' "$GOT" | tr ',' '\n' | wc -l | tr -d ' ') callers, read back; ask_token still present"

for c in "${CALLERS[@]}"; do
  if [ "$c" = recall ]; then
    step "Recall's copy"
    TOK="$(printf '%s' "$GOT" | tr ',' '\n' | sed -n 's/^recall=//p')"
    [ -n "$TOK" ] || die "recall has no token after the merge."
    # patch keeps ask_token, which seed-llm-caller-tokens.sh puts at the same path. put -cas=0 only creates.
    printf '%s' "$TOK" | vault kv patch "$RECALL_PATH" token=- >/dev/null 2>&1 \
      || printf '%s' "$TOK" | vault kv put -cas=0 "$RECALL_PATH" token=- >/dev/null \
      || die "vault could not write $RECALL_PATH."
    [ "$(vault kv get -field=token "$RECALL_PATH")" = "$TOK" ] || die "the read-back of $RECALL_PATH does not match."
    echo "  $RECALL_PATH token: ${#TOK} characters, read back"
    unset TOK
  fi
done
for c in "${CALLERS[@]}"; do
  if [ "$c" = mcp-lab ]; then
    step "The lab MCP's copy"
    TOK="$(printf '%s' "$GOT" | tr ',' '\n' | sed -n 's/^mcp-lab=//p')"
    [ -n "$TOK" ] || die "mcp-lab has no token after the merge."
    printf '%s' "$TOK" | vault kv put "$MCP_LAB_PATH" token=- >/dev/null || die "vault kv put failed for $MCP_LAB_PATH."
    [ "$(vault kv get -field=token "$MCP_LAB_PATH")" = "$TOK" ] || die "the read-back of $MCP_LAB_PATH does not match."
    echo "  $MCP_LAB_PATH token: ${#TOK} characters, read back"
    unset TOK
  fi
done
unset NEW GOT EXISTING
echo
echo "Next: deploy pete-bot so the gateway reads door_tokens (and, for mcp-lab, lab-agent reads its own path), then set THALAMUS_URL and THALAMUS_TOKEN for Recall."
