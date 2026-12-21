#!/usr/bin/env bash
# seed-keys-cloudflare.sh — put the Cloudflare API token that .github/workflows/keys.yml uses into
# Vault at kv/services/keys-cloudflare, with the account id it works on.
#
# ⚠ PEDRO RUNS THIS, on the Mac with his own Vault login (PET-511). No session runs it.
#
# WHAT THE TOKEN MAY DO. Create it in the Cloudflare dashboard, My Profile > API Tokens > Create
# Custom Token, with exactly one permission: Account > Access: Service Tokens > Edit, on the one
# account. Nothing else: no zone, DNS, tunnel or Access app permission. keys.yml creates,
# rotates and deletes agent-* service tokens with it, and nothing more.
#
# WHAT THIS CHECKS BEFORE IT WRITES:
#   1. Cloudflare says the token is active (/user/tokens/verify).
#   2. The token can list the service tokens of the account in kv/iac/cloudflare.
#   2a. It cannot read zones, tunnels or Access apps. This probes three likely mistakes; it
#       cannot prove the token holds no other permission.
#   3. The token is not the Terraform token at kv/iac/cloudflare.
#
# WHERE THE TOKEN COMES FROM. The clipboard: copy it from the dashboard, then run this. The
# script clears the clipboard once Vault holds the token. The token never reaches argv, the
# terminal or a transcript: curl reads its header from stdin.
#
#   Vault token: $VAULT_TOKEN, else the macOS Keychain item $VAULT_TOKEN_KEYCHAIN_ITEM.
#   Account id: field account_id of kv/iac/cloudflare, else $CF_ACCOUNT_ID.
#
# Usage: ./scripts/seed-keys-cloudflare.sh
set -euo pipefail
umask 077

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
HOMELAB="$REPO_ROOT/environments/homelab"

export VAULT_ADDR="${VAULT_ADDR:-https://192.168.50.223:8200}"
export VAULT_CACERT="${VAULT_CACERT:-$HOMELAB/vault-ca.crt}"
VAULT_TOKEN_KEYCHAIN_ITEM="${VAULT_TOKEN_KEYCHAIN_ITEM:-vault-root-token}"
VAULT_PATH="kv/services/keys-cloudflare"
TF_VAULT_PATH="kv/iac/cloudflare"
CF_API="https://api.cloudflare.com/client/v4"

die()  { printf '\033[31mERROR\033[0m %s\n' "$*" >&2; exit 1; }
step() { printf '\n\033[1m==> %s\033[0m\n' "$*"; }

case "${1:-}" in -h|--help) sed -n '2,24p' "$0"; exit 0 ;; esac
for t in vault curl jq security pbpaste pbcopy; do command -v "$t" >/dev/null || die "$t not in PATH"; done

TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT

cf_get() {  # <token file> <path> <out file>; prints the HTTP status
  printf 'Authorization: Bearer %s\n' "$(cat "$1")" | curl -sS --max-time 20 -o "$3" -w '%{http_code}' \
    -H @- "$CF_API$2"
}

step "Reading the token from the clipboard"
pbpaste | tr -d '[:space:]' > "$TMP/key"
LEN="$(wc -c < "$TMP/key" | tr -d ' ')"
[ "$LEN" -ge 30 ] || die "The clipboard holds $LEN characters. Copy the token from the Cloudflare dashboard, and run this again."
grep -q '^[A-Za-z0-9_-]*$' "$TMP/key" || die "The token holds characters outside [A-Za-z0-9_-]. Copy it again."
echo "  $LEN characters, no whitespace."

step "Asking Cloudflare whether the token is active"
CODE="$(cf_get "$TMP/key" /user/tokens/verify "$TMP/verify.json")" || die "Cannot reach $CF_API."
[ "$CODE" = 200 ] && [ "$(jq -r '.result.status // empty' "$TMP/verify.json")" = active ] \
  || die "Cloudflare answered /user/tokens/verify with HTTP $CODE. The token is wrong, revoked or expired."
echo "  active."

step "Authenticating to Vault"
[ -f "$VAULT_CACERT" ] || die "VAULT_CACERT not found at '$VAULT_CACERT'. Run the script from the repo, or export VAULT_CACERT."
if [ -z "${VAULT_TOKEN:-}" ]; then
  if [ "${VAULT_ALLOW_KEYCHAIN_ROOT:-}" = 1 ]; then
    VAULT_TOKEN="$(security find-generic-password -s "$VAULT_TOKEN_KEYCHAIN_ITEM" -w 2>/dev/null || true)"
  else
    echo "PET-1060: scripts no longer read the saved root token from the Keychain by default. Set VAULT_TOKEN to a tagged token from scripts/mint-root-change-token.sh, or set VAULT_ALLOW_KEYCHAIN_ROOT=1 for this run." >&2
  fi
fi
[ -n "${VAULT_TOKEN:-}" ] || die "No Vault token. Export VAULT_TOKEN, or store it in the Keychain item '$VAULT_TOKEN_KEYCHAIN_ITEM'."
export VAULT_TOKEN
vault token lookup >/dev/null 2>&1 || die "Vault rejected the token, or $VAULT_ADDR is unreachable.
  Run ./scripts/pet-secrets doctor to see whether Vault is sealed."

step "Reading the account id from $TF_VAULT_PATH"
# The account id is not secret, and kv/iac/cloudflare already holds it for Terraform. Reading
# it here means the token needs no account-read permission: an Access: Service Tokens token
# sees 0 accounts at /accounts (Pedro's Mac run, 2026-11-12). The service-token list below
# proves the token works on this account.
ACCOUNT_ID="${CF_ACCOUNT_ID:-$(vault kv get -field=account_id "$TF_VAULT_PATH" 2>/dev/null || true)}"
printf '%s' "$ACCOUNT_ID" | grep -Eq '^[0-9a-f]{32}$' \
  || die "No 32-hex account_id at $TF_VAULT_PATH. Export CF_ACCOUNT_ID from the dashboard URL, and run this again."
echo "  account $ACCOUNT_ID."

step "Checking it can list Access service tokens"
CODE="$(cf_get "$TMP/key" "/accounts/$ACCOUNT_ID/access/service_tokens?per_page=1" "$TMP/st.json")" || die "Cannot reach $CF_API."
[ "$CODE" = 200 ] || die "Cloudflare answered the service-token list with HTTP $CODE.
  Give the token Account > Access: Service Tokens > Edit, and run this again."
echo "  it can."

step "Checking it can do nothing else it might have been given by mistake"
# Cloudflare cannot list a token's own permissions without API Tokens Read, so this probes
# three likely mistakes instead: zones, tunnels and Access apps. A pass does not prove the token
# holds no other permission; check the dashboard's summary.
#
# A token without the permission gets either a refusal or HTTP 200 with an empty list:
# Cloudflare answered /cfd_tunnel with 200 and no result for Pedro's Service Tokens-only token
# (2026-11-12). This account has a zone, a tunnel and Access apps, so a token that can read any
# of them gets a non-empty list. That is the only verdict that fails.
probe() {  # <label> <path>
  local code n
  code="$(cf_get "$TMP/key" "$2" "$TMP/p.json")" || die "Cannot reach $CF_API."
  case "$code" in
    200)
      # Count only a real array: jq gives length 0 for null, {} and "", which would pass.
      n="$(jq -e '.result | if type == "array" then length else error("no list") end' "$TMP/p.json" 2>/dev/null)" \
        || die "Cloudflare answered $1 with HTTP 200 but no result list; cannot tell what the token reads."
      case "$n" in
        0) echo "  $1: empty, so not readable." ;;
        *) die "The token can read $1 ($n seen). Give it only Account > Access: Service Tokens > Edit." ;;
      esac ;;
    4??) echo "  $1: refused (HTTP $code)." ;;
    *) die "Cloudflare answered $1 with HTTP $code; cannot tell what the token reads." ;;
  esac
}
probe zones "/zones?per_page=1"
probe tunnels "/accounts/$ACCOUNT_ID/cfd_tunnel?per_page=1"
probe "Access apps" "/accounts/$ACCOUNT_ID/access/apps?per_page=1"
echo "  zones, tunnels and Access apps are not readable."

step "Checking this is not the Terraform token"
if vault kv get -field=api_token "$TF_VAULT_PATH" > "$TMP/tf" 2>/dev/null; then
  cmp -s "$TMP/key" <(tr -d '[:space:]' < "$TMP/tf") \
    && die "This is the Terraform token at $TF_VAULT_PATH. keys.yml needs its own, scoped to Access service tokens."
  echo "  it is a different token."
else
  echo "  could not read $TF_VAULT_PATH to compare; continuing, since the scope checks above passed."
fi
rm -f "$TMP/tf"

step "Writing $VAULT_PATH"
jq -n --rawfile key "$TMP/key" --arg account_id "$ACCOUNT_ID" \
  '{api_token: ($key | rtrimstr("\n")), account_id: $account_id}' \
  | vault kv put "$VAULT_PATH" - >/dev/null

step "Verifying by read-back (never printing the token)"
vault kv get -field=api_token "$VAULT_PATH" > "$TMP/back" 2>/dev/null || die "Could not read $VAULT_PATH back."
cmp -s "$TMP/key" <(tr -d '\n' < "$TMP/back") || die "The token read back from Vault differs from the one given."
[ "$(vault kv get -field=account_id "$VAULT_PATH")" = "$ACCOUNT_ID" ] || die "account_id read-back mismatch."
echo "  api_token matches, account_id=$ACCOUNT_ID."

printf '' | pbcopy
echo "  Cleared the clipboard."

step "Next"
cat <<TXT
  Dispatch .github/workflows/keys.yml with action=list to prove the keys-list role, then
  action=sync. Approve the sync's lab-write step after you read its plan.
TXT
