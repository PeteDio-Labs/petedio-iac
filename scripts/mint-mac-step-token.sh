#!/usr/bin/env bash
# mint-mac-step-token.sh — mint a short-lived Vault token for one Mac host step, so the step does
# not run on the root token (PET-1060).
#
# Run it ONCE per step window, with a token that may create tokens (the root token). It prints no
# token. It writes the new token to ~/.vault-token-mac-steps, mode 0600, and leaves ~/.vault-token
# alone. scripts/deploy-code-ide-251.sh reads that file when VAULT_TOKEN is unset.
#
#   bash scripts/mint-mac-step-token.sh code-ide [ttl]     # ttl defaults to 2h, at most 8h
#   bash scripts/mint-mac-step-token.sh gateway [ttl]      # a gateway proof: reads kv/services/llm-gateway
#   bash scripts/mint-mac-step-token.sh --check [step]     # read only: is the saved token exactly that step's policy, with a ttl
#
# Steps: code-ide -> policy mac-code-ide (read kv/coding-interview/deploy-key).
#        gateway  -> policy mac-llm-gateway-coder (read kv/services/llm-gateway-coder, data and metadata).
# FAILS CLOSED. It exits non-zero unless the saved token looks up with exactly the one policy
# (plus default) and a ttl, and it prints what it checked.
set -uo pipefail
set +x

FILE="${MAC_STEP_TOKEN_FILE:-$HOME/.vault-token-mac-steps}"
export VAULT_ADDR="${VAULT_ADDR:-https://192.168.50.223:8200}"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
export VAULT_CACERT="${VAULT_CACERT:-$SCRIPT_DIR/../environments/homelab/vault-ca.crt}"

die() { printf 'ABORT: %s\n' "$*" >&2; exit 1; }
for t in vault jq; do command -v "$t" >/dev/null || die "$t not in PATH"; done

# check <policy> <max-seconds>: the saved token must carry exactly that policy (plus default), no
# other, and a ttl above 0 and at most max-seconds.
check() {
  local want="$1" max="$2" info
  [ -s "$FILE" ] || die "no token file at $FILE"
  info="$(VAULT_TOKEN="$(cat "$FILE")" vault token lookup -format=json 2>/dev/null)" \
    || die "the saved token does not look up (expired or revoked)"
  printf '%s' "$info" | jq -r '"checked: policies=\(.data.policies|join(",")) ttl=\(.data.ttl)s"'
  printf '%s' "$info" | jq -e --arg want "$want" --argjson max "$max" \
    '(.data.policies | map(select(. != "default")) | sort) == [$want] and (.data.ttl | type == "number" and . > 0 and . <= $max)' >/dev/null \
    || die "the saved token is not exactly policy $want with a ttl of 1 to $max seconds"
}

if [ "${1:-}" = "--check" ]; then
  case "${2:-code-ide}" in
    code-ide) check mac-code-ide 28800 ;;
    gateway) check mac-llm-gateway-coder 28800 ;;
    *) die "usage: $0 --check [code-ide|gateway]" ;;
  esac
  exit 0
fi

step="${1:-}"; ttl="${2:-2h}"
case "$step" in
  code-ide) policy="mac-code-ide" ;;
  gateway) policy="mac-llm-gateway-coder" ;;
  *) die "usage: $0 code-ide|gateway [ttl] | --check [code-ide|gateway]" ;;
esac
# ttl is Nh or Nm. Check the digits first, then convert to minutes and hold it to 480 (eight hours).
printf '%s' "${ttl%[hm]}" | grep -Eq '^[1-9][0-9]{0,3}$' || die "ttl must be a positive whole number, got '$ttl'"
case "$ttl" in
  [0-9]*h) mins=$(( ${ttl%h} * 60 )) ;;
  [0-9]*m) mins=${ttl%m} ;;
  *) die "ttl must look like 2h or 90m, got '$ttl'" ;;
esac
[ "$mins" -ge 1 ] && [ "$mins" -le 480 ] || die "ttl must be 1m to 8h (480m), got '$ttl'"

vault policy read "$policy" >/dev/null 2>&1 || die "policy $policy is not in Vault. Merge and apply mac-steps.tf first."
umask 077
tmp="$(mktemp "$FILE.XXXXXX")" || die "cannot create a file beside $FILE"
trap 'rm -f "$tmp"' EXIT
vault token create -orphan -policy="$policy" -ttl="$ttl" -explicit-max-ttl="$ttl" \
  -display-name="mac-step-$step" -field=token > "$tmp" 2>/dev/null \
  || die "the token create was refused. Your token cannot create tokens."
mv "$tmp" "$FILE"; trap - EXIT
chmod 600 "$FILE"
echo "wrote $FILE (mode 600); ~/.vault-token is unchanged"
check "$policy" $(( mins * 60 ))
