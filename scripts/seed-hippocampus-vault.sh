#!/usr/bin/env bash
# seed-hippocampus-vault.sh: mint Hippocampus's two bearer tokens at kv/services/hippocampus
# (PET-1152).
#
# NO CLAUDE SESSION RUNS THIS SCRIPT. Pedro runs it with his own Vault login.
#
#   seed-hippocampus-vault.sh create    mint token_claude and token_tidy; refuses if either exists
#   seed-hippocampus-vault.sh rotate    replace both
#
# No value reaches argv, stdout or stderr. Tokens go from openssl to Vault through a pipe, and
# the script prints field names and the secret version. Then run scripts/deploy-hippocampus.sh.
# To hand a caller its token: vault kv get -field=token_claude kv/services/hippocampus | pbcopy
set -euo pipefail
umask 077

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
export VAULT_ADDR="${VAULT_ADDR:-https://192.168.50.223:8200}"
export VAULT_CACERT="${VAULT_CACERT:-$REPO_ROOT/environments/homelab/vault-ca.crt}"
KEYCHAIN_ITEM="${VAULT_TOKEN_KEYCHAIN_ITEM:-vault-root-token}"
SECRET_PATH="kv/services/hippocampus"

die() { printf 'ERROR: %s\n' "$*" >&2; exit 1; }
[ $# -eq 1 ] || die "usage: $(basename "$0") create|rotate"
ACTION="$1"
case "$ACTION" in create|rotate) ;; *) die "usage: $(basename "$0") create|rotate" ;; esac

for t in vault jq openssl; do command -v "$t" >/dev/null || die "$t not in PATH."; done
if [ -z "${VAULT_TOKEN:-}" ]; then
  VAULT_TOKEN="$(security find-generic-password -s "$KEYCHAIN_ITEM" -w 2>/dev/null || true)"
fi
[ -n "${VAULT_TOKEN:-}" ] || die "no Vault token: set VAULT_TOKEN or add the Keychain item $KEYCHAIN_ITEM."
export VAULT_TOKEN
vault token lookup >/dev/null 2>&1 || die "Vault token invalid or Vault unreachable."

EXISTING="$(vault kv get -format=json "$SECRET_PATH" 2>/dev/null || echo '{}')"
has_data() { printf '%s' "$EXISTING" | jq -e '.data.data' >/dev/null 2>&1; }

if has_data; then
  [ "$ACTION" = "rotate" ] || die "$SECRET_PATH already exists. Use rotate to replace the tokens."
  VERSION="$(printf '%s' "$EXISTING" | jq -r '.data.metadata.version')"
  CAS="-cas=$VERSION"
else
  [ "$ACTION" = "create" ] || die "$SECRET_PATH does not exist. Use create."
  CAS="-cas=0"
fi

# Both tokens in one write, check-and-set on the version just read, so a concurrent write fails
# this one instead of being clobbered. `tr -d '\n'` keeps each value on one line of the env file.
T1="$(openssl rand -hex 32 | tr -d '\n')"
T2="$(openssl rand -hex 32 | tr -d '\n')"
RESULT="$(jq -n --arg a "$T1" --arg b "$T2" '{token_claude:$a, token_tidy:$b}' | vault kv put -format=json "$CAS" "$SECRET_PATH" -)"
unset T1 T2
echo "version: $(printf '%s' "$RESULT" | jq -r '.data.version')"

# Read back the field names and lengths only.
vault kv get -format=json "$SECRET_PATH" | jq -r '.data.data | to_entries[] | "  \(.key): \(.value|length) characters"'
echo "Next: scripts/deploy-hippocampus.sh"
