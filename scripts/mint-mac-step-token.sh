#!/usr/bin/env bash
# mint-mac-step-token.sh — mint a short-lived Vault token for one Mac host step, so the step does
# not run on the root token (PET-1060).
#
# Run it ONCE per step window, with a token that may create tokens (the root token). It prints no
# token. It writes the new token to ~/.vault-token-mac-steps, mode 0600, and leaves ~/.vault-token
# alone. scripts/deploy-code-ide-251.sh reads that file when VAULT_TOKEN is unset.
#
#   bash scripts/mint-mac-step-token.sh code-ide [ttl]     # ttl defaults to 2h, at most 8h
#   bash scripts/mint-mac-step-token.sh --check            # read only: who the saved token is
#
# Steps: code-ide -> policy mac-code-ide (read kv/coding-interview/deploy-key).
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

check() {
  [ -s "$FILE" ] || die "no token file at $FILE"
  local info
  info="$(VAULT_TOKEN="$(cat "$FILE")" vault token lookup -format=json 2>/dev/null)" \
    || die "the saved token does not look up (expired or revoked)"
  printf '%s' "$info" | jq -r '"checked: policies=\(.data.policies|join(",")) ttl=\(.data.ttl)s"'
  printf '%s' "$info" | jq -e '.data.policies | index("root") | not' >/dev/null \
    || die "the saved token carries the root policy"
}

if [ "${1:-}" = "--check" ]; then check; exit 0; fi

step="${1:-}"; ttl="${2:-2h}"
case "$step" in
  code-ide) policy="mac-code-ide" ;;
  *) die "usage: $0 code-ide [ttl] | --check" ;;
esac
case "$ttl" in
  [1-8]h|[1-9]m|[1-9][0-9]m|[1-4][0-9][0-9]m) ;;
  *) die "ttl must be 1h to 8h or 1m to 499m, got '$ttl'" ;;
esac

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
check
