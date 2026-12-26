#!/usr/bin/env bash
# seed-llm-caller-tokens.sh: place one bearer per caller for the gateway's POST /v1/ask, /v1/chat, /v1/batch
# and /v1/mode (thalamus#11, PET-1080, CHG-0002), so each caller proves who it is and the shared ask_token can retire.
# Pedro runs it, or the Mac on his word.
#
# WHAT IT WRITES
#   kv/services/llm-gateway   caller_tokens   name=token pairs, comma-separated, one per caller
# It adds the callers you name and keeps every caller already there. A caller that exists keeps its
# token unless you pass --rotate. It never prints a token. It keeps door_tokens and ask_token as they are.
# The caller `recall` also gets a copy at kv/services/search-thalamus (field `ask_token`), a path Recall's deploy
# already reads, so it gets that one bearer and no other caller's (PET-1023). Other fields there are kept.
#
# THE ORDER
#   1. scripts/seed-llm-gateway.sh has created kv/services/llm-gateway (this script refuses without it).
#   2. this script, naming each caller (for example reflex pulse).
#   3. a deploy of pete-bot: the gateway then reads LLM_CALLER_TOKENS and still accepts ask_token.
#   4. each caller's deploy reads its own entry from caller_tokens and stops using ask_token.
#   5. when every caller has moved, set llm_gateway_retire_ask_token: true in configure-pete-bot.yml.
#
# Usage:
#   ./scripts/seed-llm-caller-tokens.sh reflex pulse            # add those callers
#   ./scripts/seed-llm-caller-tokens.sh --rotate reflex         # replace reflex's token
#
#   Vault token: $VAULT_TOKEN, else the macOS Keychain item when VAULT_ALLOW_KEYCHAIN_ROOT=1 (PET-1060).
set -euo pipefail
umask 077

ROTATE=0
CALLERS=()
for arg in "$@"; do
  case "$arg" in
    --rotate) ROTATE=1 ;;
    -h|--help) sed -n '2,24p' "$0"; exit 0 ;;
    -*) printf 'unknown argument: %s\n' "$arg" >&2; exit 2 ;;
    *) CALLERS+=("$arg") ;;
  esac
done
[ "${#CALLERS[@]}" -gt 0 ] || { printf 'name at least one caller, for example: reflex\n' >&2; exit 2; }
for c in "${CALLERS[@]}"; do
  [[ "$c" =~ ^[a-z0-9][a-z0-9-]{0,39}$ ]] || { printf 'caller "%s" must match [a-z0-9-], 1-40 characters\n' "$c" >&2; exit 2; }
done

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
GW_PATH="kv/services/llm-gateway"
RECALL_PATH="kv/services/search-thalamus"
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
# Read the whole path once. Only a successful read that lacks the field means "no callers yet": a failed read stops
# the script, because an empty value would make the patch below drop every caller already there.
SNAP="$(vault kv get -format=json "$GW_PATH")" || die "Vault failed the read of $GW_PATH, so nothing was written."
EXISTING="$(SNAP="$SNAP" python3 -c 'import json, os; print(json.loads(os.environ["SNAP"])["data"]["data"].get("caller_tokens", ""))')" || die "the read of $GW_PATH was not readable JSON, so nothing was written."
# The merge runs in python with the values in the environment and on stdin, so no token reaches argv.
TAKEN="$(SNAP="$SNAP" python3 -c 'import json, os; print(json.loads(os.environ["SNAP"])["data"]["data"].get("door_tokens", ""))')"
ASK="$(vault kv get -field=ask_token "$GW_PATH")"
NEW="$(TAKEN="$TAKEN" ASK="$ASK" EXISTING="$EXISTING" ROTATE="$ROTATE" CALLERS="${CALLERS[*]}" python3 -c '
import os, secrets, string, sys
pairs = [p for p in os.environ["EXISTING"].split(",") if p]
taken = set(p.split("=", 1)[1] for p in os.environ["TAKEN"].split(",") if "=" in p) | {os.environ["ASK"]}
d = dict(p.split("=", 1) for p in pairs)
alpha = string.ascii_letters + string.digits
made = []
for c in os.environ["CALLERS"].split():
    if c not in d or os.environ["ROTATE"] == "1":
        t = "".join(secrets.choice(alpha) for _ in range(48))
        if t in taken:
            sys.exit("a minted token repeats a stored one; run again")
        d[c] = t
        made.append(c)
sys.stderr.write("minted: " + (", ".join(made) or "none (all callers already had a token)") + "\n")
print(",".join(f"{k}={v}" for k, v in d.items()))')"
printf '%s' "$NEW" | vault kv patch "$GW_PATH" caller_tokens=- >/dev/null || die "vault kv patch failed for $GW_PATH."
GOT="$(vault kv get -field=caller_tokens "$GW_PATH")" || die "the read-back of caller_tokens failed."
[ "$GOT" = "$NEW" ] || die "the read-back of caller_tokens does not match the write."
vault kv get -field=ask_token "$GW_PATH" >/dev/null || die "ask_token is gone from $GW_PATH after the patch."
echo "  caller_tokens: $(printf '%s' "$GOT" | tr ',' '\n' | wc -l | tr -d ' ') callers, read back; ask_token still present"

for c in "${CALLERS[@]}"; do
  if [ "$c" = recall ]; then
    step "Recall's copy"
    TOK="$(printf '%s' "$GOT" | tr ',' '\n' | sed -n 's/^recall=//p')"
    [ -n "$TOK" ] || die "recall has no token after the merge."
    # patch keeps the path's other fields. put -cas=0 only creates, so it can never replace an existing secret.
    printf '%s' "$TOK" | vault kv patch "$RECALL_PATH" ask_token=- >/dev/null 2>&1 \
      || printf '%s' "$TOK" | vault kv put -cas=0 "$RECALL_PATH" ask_token=- >/dev/null \
      || die "vault could not write $RECALL_PATH."
    [ "$(vault kv get -field=ask_token "$RECALL_PATH")" = "$TOK" ] || die "the read-back of $RECALL_PATH does not match."
    echo "  $RECALL_PATH ask_token: ${#TOK} characters, read back"
    unset TOK
  fi
done
unset NEW GOT EXISTING TAKEN ASK SNAP
echo
echo "Next: deploy pete-bot so the gateway reads caller_tokens, then move each caller to its own token."
