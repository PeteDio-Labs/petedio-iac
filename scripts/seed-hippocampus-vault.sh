#!/usr/bin/env bash
# seed-hippocampus-vault.sh: mint Hippocampus's two bearer tokens at kv/services/hippocampus
# (PET-1152).
#
# NO CLAUDE SESSION RUNS THIS SCRIPT. Pedro runs it with his own Vault login.
#
#   seed-hippocampus-vault.sh create    mint token_claude and token_tidy; refuses if either exists
#   seed-hippocampus-vault.sh rotate    replace both
#   seed-hippocampus-vault.sh add-search  add token_search (Recall's read-only caller, PET-1159); touches no other field
#   seed-hippocampus-vault.sh add-callers add token_desk, token_codex and token_qwen_code (the review ledger, CHG-0024); touches no other field
#
#   seed-hippocampus-vault.sh add-wake  add token_wake (the host watcher, PET-1371); touches no other field.
#                                       Deploy the Hippocampus release that knows the `wake` caller FIRST:
#                                       an older binary refuses to start on a caller it does not know.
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
[ $# -eq 1 ] || die "usage: $(basename "$0") create|rotate|add-search|add-callers|add-wake"
ACTION="$1"
case "$ACTION" in create|rotate|add-search|add-callers|add-wake) ;; *) die "usage: $(basename "$0") create|rotate|add-search|add-callers|add-wake" ;; esac

for t in vault jq openssl; do command -v "$t" >/dev/null || die "$t not in PATH."; done
if [ -z "${VAULT_TOKEN:-}" ]; then
  if [ "${VAULT_ALLOW_KEYCHAIN_ROOT:-}" = 1 ]; then
    VAULT_TOKEN="$(security find-generic-password -s "$KEYCHAIN_ITEM" -w 2>/dev/null || true)"
  else
    echo "PET-1060: scripts no longer read the saved root token from the Keychain by default. Set VAULT_TOKEN to a tagged token from scripts/mint-root-change-token.sh, or set VAULT_ALLOW_KEYCHAIN_ROOT=1 for this run." >&2
  fi
fi
[ -n "${VAULT_TOKEN:-}" ] || die "no Vault token: set VAULT_TOKEN or add the Keychain item $KEYCHAIN_ITEM."
export VAULT_TOKEN
vault token lookup >/dev/null 2>&1 || die "Vault token invalid or Vault unreachable."

# Only "no value found" means the path is new. Any other failure (permission, Vault down) stops here.
ERRF="$(mktemp)"; trap 'rm -f "$ERRF"' EXIT
if ! EXISTING="$(vault kv get -format=json "$SECRET_PATH" 2>"$ERRF")"; then
  grep -q "No value found" "$ERRF" || die "cannot read $SECRET_PATH: $(head -c 200 "$ERRF")"
  EXISTING='{}'
fi
has_data() { printf '%s' "$EXISTING" | jq -e '.data.data' >/dev/null 2>&1; }

if [ "$ACTION" = "add-search" ]; then
  has_data || die "$SECRET_PATH does not exist. Run create first."
  printf '%s' "$EXISTING" | jq -e '.data.data.token_search' >/dev/null 2>&1 && die "token_search already exists. Rotate by hand if needed."
  VERSION="$(printf '%s' "$EXISTING" | jq -r '.data.metadata.version')"
  # kv patch changes only this field, with check-and-set on the version just read.
  T3="$(openssl rand -hex 32 | tr -d '\n')"; export T3
  RESULT="$(jq -n '{token_search: env.T3}' | vault kv patch -format=json "-cas=$VERSION" "$SECRET_PATH" -)"
  unset T3
  echo "version: $(printf '%s' "$RESULT" | jq -r '.data.version')"
  vault kv get -format=json "$SECRET_PATH" | jq -r '.data.data | to_entries[] | "  \(.key): \(.value|length) characters"'
  echo "Next: scripts/deploy-hippocampus.sh (installs the caller on 253), then scripts/deploy-search.sh (hands Recall the same token)."
  exit 0
fi
if [ "$ACTION" = "add-wake" ]; then
  has_data || die "$SECRET_PATH does not exist. Run create first."
  printf '%s' "$EXISTING" | jq -e '.data.data.token_wake' >/dev/null 2>&1 && die "token_wake already exists. Rotate by hand if needed."
  # An old binary would refuse to start once a deploy renders the caller, so ask the running one first.
  command -v curl >/dev/null || die "curl not in PATH."
  HEALTH="$(curl -fsS -m 10 "${HIPPOCAMPUS_URL:-http://192.168.50.253:8530}/health")" || die "cannot read the journal's /health, so the running release is unknown."
  printf '%s' "$HEALTH" | jq -e '.wake == true' >/dev/null || die "the running Hippocampus does not know the wake caller. Merge and deploy its release first."
  VERSION="$(printf '%s' "$EXISTING" | jq -r '.data.metadata.version')"
  T7="$(openssl rand -hex 32 | tr -d '\n')"; export T7
  RESULT="$(jq -n '{token_wake: env.T7}' | vault kv patch -format=json "-cas=$VERSION" "$SECRET_PATH" -)"
  unset T7
  echo "version: $(printf '%s' "$RESULT" | jq -r '.data.version')"
  vault kv get -format=json "$SECRET_PATH" | jq -r '.data.data | to_entries[] | "  \(.key): \(.value|length) characters"'
  echo "Next: scripts/deploy-hippocampus.sh (installs the caller on 253), then petedio-workspace scripts/host-pickup/install-wake-token.ts on the host."
  exit 0
fi
if [ "$ACTION" = "add-callers" ]; then
  has_data || die "$SECRET_PATH does not exist. Run create first."
  # All three or none: a partial set would leave one reviewer writing under another's name.
  for f in token_desk token_codex token_qwen_code; do
    printf '%s' "$EXISTING" | jq -e --arg f "$f" '.data.data[$f]' >/dev/null 2>&1 && die "$f already exists. Rotate by hand if needed."
  done
  VERSION="$(printf '%s' "$EXISTING" | jq -r '.data.metadata.version')"
  T4="$(openssl rand -hex 32 | tr -d '\n')"; T5="$(openssl rand -hex 32 | tr -d '\n')"; T6="$(openssl rand -hex 32 | tr -d '\n')"
  export T4 T5 T6
  RESULT="$(jq -n '{token_desk: env.T4, token_codex: env.T5, token_qwen_code: env.T6}' | vault kv patch -format=json "-cas=$VERSION" "$SECRET_PATH" -)"
  unset T4 T5 T6
  echo "version: $(printf '%s' "$RESULT" | jq -r '.data.version')"
  vault kv get -format=json "$SECRET_PATH" | jq -r '.data.data | to_entries[] | "  \(.key): \(.value|length) characters"'
  echo "Next: scripts/deploy-hippocampus.sh (installs the callers on 253). Then reflex deploy.yml hands the desk its token (DESK_LEDGER_TOKEN)."
  exit 0
fi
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
# jq reads the values from its environment, never from argv, where ps would show them.
export T1 T2
# Rotate patches, so the optional callers (search, desk, codex, qwen-code, muse, wake) stay in the secret.
if [ "$ACTION" = "rotate" ]; then VERB="patch"; else VERB="put"; fi
RESULT="$(jq -n '{token_claude: env.T1, token_tidy: env.T2}' | vault kv "$VERB" -format=json "$CAS" "$SECRET_PATH" -)"
unset T1 T2
echo "version: $(printf '%s' "$RESULT" | jq -r '.data.version')"

# Read back the field names and lengths only.
vault kv get -format=json "$SECRET_PATH" | jq -r '.data.data | to_entries[] | "  \(.key): \(.value|length) characters"'
echo "Next: scripts/deploy-hippocampus.sh"
