#!/usr/bin/env bash
# seed-failover-dns.sh — put a Cloudflare token that can edit DNS records on pdlab.dev into AWS
# Parameter Store at /petedio-watchdog/failover_cloudflare, with the zone id. The failover switch
# (PET-936) reads it to move one record between the Lab and AWS.
#
# ⚠ PEDRO RUNS THIS, on the Mac with his own Vault login and an AWS profile (PET-511). No session
# runs it.
#
# WHY NOT TERRAFORM. A parameter Terraform writes is readable by the apply keys, which sit in Vault
# and edit the function. This script writes it directly, so Terraform never holds the write and the
# token is not in Vault at all. An earlier version wrote kv/services/failover-dns; the Next step
# below deletes that copy.
#
# WHAT THE TOKEN MAY DO. Create it in the Cloudflare dashboard, My Profile > API Tokens > Create
# Custom Token, with exactly one permission: Zone > DNS > Edit, on the one zone pdlab.dev. Nothing
# else. Cloudflare cannot limit a token to one record, so the switch code edits only the CNAME it
# names.
#
# WHAT THIS CHECKS BEFORE IT WRITES:
#   1. Cloudflare says the token is active (/user/tokens/verify).
#   2. The token can list DNS records in the zone from kv/iac/cloudflare.
#   2a. It cannot read tunnels or Access apps (two likely mistakes; it cannot prove the token holds
#       no other permission, so check the dashboard's summary).
#   3. The token is not the Terraform token or another Cloudflare token Vault holds.
#   4. The AWS profile is account 847547470418. The write is read back by digest only.
#
# The token comes from the clipboard, which the script clears at the end. It never reaches argv, the
# terminal or a transcript: curl reads its header from stdin.
#
#   Vault token: $VAULT_TOKEN, else the macOS Keychain item $VAULT_TOKEN_KEYCHAIN_ITEM.
#   Zone and account id: fields of kv/iac/cloudflare, else $CF_ZONE_ID and $CF_ACCOUNT_ID.
#
# Usage: ./scripts/seed-failover-dns.sh --profile <aws profile>
set -euo pipefail
umask 077

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
HOMELAB="$REPO_ROOT/environments/homelab"

export VAULT_ADDR="${VAULT_ADDR:-https://192.168.50.223:8200}"
export VAULT_CACERT="${VAULT_CACERT:-$HOMELAB/vault-ca.crt}"
VAULT_TOKEN_KEYCHAIN_ITEM="${VAULT_TOKEN_KEYCHAIN_ITEM:-vault-root-token}"
PARAM="/petedio-watchdog/failover_cloudflare"
ACCT="847547470418"; REGION="us-east-2"; PROFILE=""
TF_VAULT_PATH="kv/iac/cloudflare"
KEYS_VAULT_PATH="kv/services/keys-cloudflare"
LOGS_VAULT_PATH="kv/services/cloudflare-logs"
CF_API="https://api.cloudflare.com/client/v4"

die()  { printf '\033[31mERROR\033[0m %s\n' "$*" >&2; exit 1; }
step() { printf '\n\033[1m==> %s\033[0m\n' "$*"; }

while [ $# -gt 0 ]; do
  case "$1" in
    --profile) PROFILE="${2:?--profile needs a name}"; shift 2 ;;
    -h|--help) sed -n '2,/^set -euo/p' "$0" | sed '$d'; exit 0 ;;
    *) die "Unknown argument '$1'. Usage: $0 --profile <aws profile>" ;;
  esac
done
[ -n "$PROFILE" ] || die "Pass --profile <aws profile> for account $ACCT."
for t in vault aws curl jq security pbpaste pbcopy shasum; do command -v "$t" >/dev/null || die "$t not in PATH"; done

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
  VAULT_TOKEN="$(security find-generic-password -s "$VAULT_TOKEN_KEYCHAIN_ITEM" -w 2>/dev/null || true)"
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

step "Checking the AWS profile"
aws_() { aws --profile "$PROFILE" --region "$REGION" --no-cli-pager "$@"; }
GOT="$(aws_ sts get-caller-identity --query Account --output text 2>/dev/null || true)"
[ "$GOT" = "$ACCT" ] || die "Profile '$PROFILE' is account '${GOT:-unreadable}', not $ACCT."
echo "  account $ACCT, $REGION."

step "Writing $PARAM (SecureString, overwrite)"
jq -n --rawfile key "$TMP/key" --arg zone_id "$ZONE_ID" \
  '{Name: "'"$PARAM"'", Type: "SecureString", Overwrite: true, Tier: "Standard",
    Value: ({api_token: ($key | rtrimstr("\n")), zone_id: $zone_id} | tojson)}' > "$TMP/param.json"
aws_ ssm put-parameter --cli-input-json "file://$TMP/param.json" >/dev/null || die "Could not write $PARAM."
rm -f "$TMP/param.json"

step "Verifying by digest (never printing the token)"
aws_ ssm get-parameter --with-decryption --name "$PARAM" --query Parameter.Value --output text > "$TMP/back" || die "Could not read $PARAM back."
[ "$(jq -r .api_token "$TMP/back" | tr -d '\n' | shasum -a 256 | cut -d' ' -f1)" = "$(tr -d '\n' < "$TMP/key" | shasum -a 256 | cut -d' ' -f1)" ] \
  || die "The token read back from $PARAM differs from the one given."
[ "$(jq -r .zone_id "$TMP/back")" = "$ZONE_ID" ] || die "zone_id read-back mismatch."
echo "  api_token matches ($LEN characters), zone_id=$ZONE_ID, fields: api_token, zone_id."

printf '' | pbcopy
echo "  Cleared the clipboard."

step "Next"
OLD_NAME="failover-dns"  # a name, not a path: nothing reads Vault for this token any more
cat <<TXT
  Report: parameter $PARAM written and read back by digest. Never paste the token.
  An earlier version of this script kept a copy in Vault. Delete it so the token has one home:
    vault kv metadata delete kv/services/$OLD_NAME
  (a 404 means it is already gone.)
TXT
