#!/usr/bin/env bash
# seed-failover-dns.sh — put a Cloudflare token that can edit DNS records on pdlab.dev into Vault
# at kv/services/failover-dns, with the zone id. The automatic failover switch (PET-936) uses it to
# move one record between the Lab and AWS, and back.
#
# ⚠ PEDRO RUNS THIS, on the Mac with his own Vault login (PET-511). No session runs it.
#
# WHAT THE TOKEN MAY DO. Create it in the Cloudflare dashboard, My Profile > API Tokens > Create
# Custom Token, with exactly one permission: Zone > DNS > Edit, on the one zone pdlab.dev. Nothing
# else: no account permission, no tunnel, Access app, Workers or SSL permission. Cloudflare cannot
# limit a token to one record, so the switch code itself edits only the records it names.
#
# WHAT THIS CHECKS BEFORE IT WRITES:
#   1. Cloudflare says the token is active (/user/tokens/verify).
#   2. The token can list DNS records in the zone from kv/iac/cloudflare.
#   2a. It cannot read tunnels or Access apps, which probes two likely mistakes. It cannot prove
#       the token holds no other permission; check the dashboard's summary.
#   3. The token is not the Terraform token at kv/iac/cloudflare, or another token Vault holds.
#   4. The path is absent, or you pass --rotate. The write uses check-and-set.
#
# WHERE THE TOKEN COMES FROM. The clipboard: copy it from the dashboard, then run this. The
# script clears the clipboard once Vault holds the token. The token never reaches argv, the
# terminal or a transcript: curl reads its header from stdin. This script writes Vault only;
# copying the token to AWS is a separate step.
#
#   Vault token: $VAULT_TOKEN, else the macOS Keychain item $VAULT_TOKEN_KEYCHAIN_ITEM.
#   Zone and account id: fields of kv/iac/cloudflare, else $CF_ZONE_ID and $CF_ACCOUNT_ID.
#
# Usage: ./scripts/seed-failover-dns.sh [--rotate]
set -euo pipefail
umask 077

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
HOMELAB="$REPO_ROOT/environments/homelab"

export VAULT_ADDR="${VAULT_ADDR:-https://192.168.50.223:8200}"
export VAULT_CACERT="${VAULT_CACERT:-$HOMELAB/vault-ca.crt}"
VAULT_TOKEN_KEYCHAIN_ITEM="${VAULT_TOKEN_KEYCHAIN_ITEM:-vault-root-token}"
VAULT_PATH="kv/services/failover-dns"
TF_VAULT_PATH="kv/iac/cloudflare"
KEYS_VAULT_PATH="kv/services/keys-cloudflare"
LOGS_VAULT_PATH="kv/services/cloudflare-logs"
CF_API="https://api.cloudflare.com/client/v4"
ROTATE=0

die()  { printf '\033[31mERROR\033[0m %s\n' "$*" >&2; exit 1; }
step() { printf '\n\033[1m==> %s\033[0m\n' "$*"; }

case "${1:-}" in
  -h|--help) sed -n '2,/^set -euo/p' "$0" | sed '$d'; exit 0 ;;
  --rotate) ROTATE=1 ;;
  "") ;;
  *) die "Unknown argument '$1'. Usage: $0 [--rotate]" ;;
esac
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

step "Reading the zone and account ids from $TF_VAULT_PATH"
ZONE_ID="${CF_ZONE_ID:-$(vault kv get -field=zone_id "$TF_VAULT_PATH" 2>/dev/null || true)}"
ACCOUNT_ID="${CF_ACCOUNT_ID:-$(vault kv get -field=account_id "$TF_VAULT_PATH" 2>/dev/null || true)}"
printf '%s' "$ZONE_ID" | grep -Eq '^[0-9a-f]{32}$' || die "No 32-hex zone_id at $TF_VAULT_PATH. Export CF_ZONE_ID, and run this again."
printf '%s' "$ACCOUNT_ID" | grep -Eq '^[0-9a-f]{32}$' || die "No 32-hex account_id at $TF_VAULT_PATH. Export CF_ACCOUNT_ID, and run this again."
echo "  zone $ZONE_ID, account $ACCOUNT_ID."

step "Checking it can read DNS records in the zone"
CODE="$(cf_get "$TMP/key" "/zones/$ZONE_ID/dns_records?per_page=1" "$TMP/dns.json")" || die "Cannot reach $CF_API."
[ "$CODE" = 200 ] && [ "$(jq -r '.success // empty' "$TMP/dns.json")" = true ] \
  && [ "$(jq -r '.result | length' "$TMP/dns.json")" -ge 1 ] \
  || die "Cloudflare answered the DNS read with HTTP $CODE or an empty list. Give the token Zone > DNS > Edit on pdlab.dev."
echo "  it can (read $(jq -r '.result | length' "$TMP/dns.json") record)."

step "Checking it does not hold account-level reads it should not"
probe() {  # <label> <path>
  local code n
  code="$(cf_get "$TMP/key" "$2" "$TMP/p.json")" || die "Cannot reach $CF_API."
  case "$code" in
    200)
      n="$(jq -e '.result | if type == "array" then length else error("no list") end' "$TMP/p.json" 2>/dev/null)" \
        || die "Cloudflare answered $1 with HTTP 200 but no result list; cannot tell what the token reads."
      [ "$n" = 0 ] && echo "  $1: empty, so not readable." || die "The token can read $1 ($n seen). Give it only Zone > DNS > Edit." ;;
    4??) echo "  $1: refused (HTTP $code)." ;;
    *) die "Cloudflare answered $1 with HTTP $code; cannot tell what the token reads." ;;
  esac
}
probe tunnels "/accounts/$ACCOUNT_ID/cfd_tunnel?per_page=1"
probe "Access apps" "/accounts/$ACCOUNT_ID/access/apps?per_page=1"

step "Checking this is not another token Vault already holds"
for pair in "$TF_VAULT_PATH:api_token" "$KEYS_VAULT_PATH:api_token" "$LOGS_VAULT_PATH:api_token"; do
  P="${pair%%:*}"; F="${pair##*:}"
  if vault kv get -field="$F" "$P" > "$TMP/other" 2>/dev/null; then
    cmp -s "$TMP/key" <(tr -d '[:space:]' < "$TMP/other") \
      && die "This is the token at $P. The failover token needs its own, with Zone > DNS > Edit only."
    echo "  differs from $P."
  elif [ "$P" = "$TF_VAULT_PATH" ]; then
    die "Could not read $P, so I cannot prove this is not the Terraform token. Use a Vault token that can read it."
  else
    echo "  could not read $P to compare; continuing, since the scope checks above passed."
  fi
  rm -f "$TMP/other"
done

step "Proving the path state before writing"
# `vault kv get` exits 2 for an absent path and for a 403, so read the metadata and test the message.
VERSION=0
if vault kv get -format=json "$VAULT_PATH" > "$TMP/cur.json" 2>"$TMP/cur.err"; then
  [ "$(jq -r '.data.data // empty | type' "$TMP/cur.json")" = object ] || die "The current version of $VAULT_PATH is soft-deleted. Undelete or destroy it first."
  VERSION="$(jq -r '.data.metadata.version' "$TMP/cur.json")"
  [ "$ROTATE" = 1 ] || { echo "  $VAULT_PATH exists at version $VERSION. Pass --rotate to replace the token. Nothing written."; exit 0; }
elif vault kv metadata get "$VAULT_PATH" >/dev/null 2>"$TMP/meta.err"; then
  die "This Vault token sees $VAULT_PATH but cannot read its data. Use a token with read on kv/data/services/failover-dns."
elif grep -q '^No value found at ' "$TMP/meta.err"; then
  echo "  $VAULT_PATH is absent."
else
  die "Vault refused or failed the read of $VAULT_PATH: $(head -c 200 "$TMP/meta.err")"
fi

step "Writing $VAULT_PATH (check-and-set, version $VERSION)"
jq -n --rawfile key "$TMP/key" --arg zone_id "$ZONE_ID" \
  '{api_token: ($key | rtrimstr("\n")), zone_id: $zone_id}' \
  | vault kv put -cas="$VERSION" "$VAULT_PATH" - >/dev/null

step "Verifying by read-back (never printing the token)"
vault kv get -field=api_token "$VAULT_PATH" > "$TMP/back" 2>/dev/null || die "Could not read $VAULT_PATH back."
cmp -s "$TMP/key" <(tr -d '\n' < "$TMP/back") || die "The token read back from Vault differs from the one given."
[ "$(vault kv get -field=zone_id "$VAULT_PATH")" = "$ZONE_ID" ] || die "zone_id read-back mismatch."
echo "  api_token matches ($LEN characters), zone_id=$ZONE_ID, fields: api_token, zone_id."

printf '' | pbcopy
echo "  Cleared the clipboard."

step "Next"
cat <<TXT
  Report: path $VAULT_PATH, new version $((VERSION + 1)), fields api_token ($LEN characters) and
  zone_id. Never paste the token. The switch workflow reads this path; a Vault policy for it
  ships in the failover PR.
TXT
