#!/usr/bin/env bash
# seed-oidc-totp-pedro.sh — enrol Pedro's OIDC sign-in on the Vault TOTP method (PET-1017).
#
# Run on the Mac after vault-config applies the oidc-totp login enforcement (oidc.tf). It:
#   1. checks the "PeteDio Vault" TOTP method, the oidc/ mount and the oidc-totp enforcement exist;
#   2. finds the identity entity Vault made for your OIDC sign-in (the alias is your email);
#   3. enrols that entity on the TOTP method and shows the QR code for your authenticator app;
#   4. removes the oidc-totp-test enforcement from the 2026-12-08 trial, when it still exists.
#
# NO SECRET LEAVES THIS RUN. The QR code goes to a private temporary directory and is deleted
# when you press Enter. This script prints no secret, and nothing lands in the repo.
#
#   Vault token: $VAULT_TOKEN, a tagged token from scripts/mint-root-change-token.sh (PET-1060).
#
# Usage:
#   ./scripts/seed-oidc-totp-pedro.sh            first enrolment
#   ./scripts/seed-oidc-totp-pedro.sh --reenrol  a lost phone: destroy the old secret, make a new one
set -euo pipefail
umask 077

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
HOMELAB="$(cd "$SCRIPT_DIR/.." && pwd)/environments/homelab"
export VAULT_ADDR="${VAULT_ADDR:-https://192.168.50.223:8200}"
export VAULT_CACERT="${VAULT_CACERT:-$HOMELAB/vault-ca.crt}"

MOUNT=oidc
ENFORCEMENT=oidc-totp
TEST_ENFORCEMENT=oidc-totp-test
ISSUER="PeteDio Vault"
EMAIL=pedelgadillo@gmail.com

REENROL=0
for arg in "$@"; do
  case "$arg" in
    --reenrol) REENROL=1 ;;
    -h|--help) sed -n '2,19p' "$0"; exit 0 ;;
    *) printf 'unknown argument: %s (try --help)\n' "$arg" >&2; exit 2 ;;
  esac
done

die()  { printf '\033[31mERROR\033[0m %s\n' "$*" >&2; exit 1; }
step() { printf '\n\033[1m==> %s\033[0m\n' "$*"; }

for t in vault jq base64; do command -v "$t" >/dev/null || die "$t not in PATH"; done
[ -f "$VAULT_CACERT" ] || die "VAULT_CACERT not found at '$VAULT_CACERT'."
[ -n "${VAULT_TOKEN:-}" ] || die "set VAULT_TOKEN (scripts/mint-root-change-token.sh). Nothing was written."
export VAULT_TOKEN
vault token lookup >/dev/null 2>&1 || die "Vault rejected the token, or $VAULT_ADDR is unreachable."

step "Checking oidc.tf is applied"
ACCESSOR="$(vault auth list -format=json | jq -r --arg m "$MOUNT/" '.[$m].accessor // empty')"
[ -n "$ACCESSOR" ] || die "no $MOUNT/ auth mount. Apply vault-config first."
METHOD_ID="$(vault list -format=json identity/mfa/method/totp 2>/dev/null \
  | jq -r '.[]?' | while read -r id; do
      [ "$(vault read -field=issuer "identity/mfa/method/totp/$id")" = "$ISSUER" ] && echo "$id"
    done || true)"
[ "$(printf '%s\n' "$METHOD_ID" | grep -c .)" = 1 ] \
  || die "expected one TOTP method with issuer '$ISSUER', found: '${METHOD_ID:-none}'."
vault read -format=json "identity/mfa/login-enforcement/$ENFORCEMENT" \
  | jq -e --arg a "$ACCESSOR" --arg m "$METHOD_ID" \
      '.data.auth_method_accessors == [$a] and .data.mfa_method_ids == [$m]' >/dev/null \
  || die "enforcement $ENFORCEMENT is missing or names another mount or method. Apply vault-config first."
echo "mount accessor $ACCESSOR, TOTP method $METHOD_ID, enforcement $ENFORCEMENT: present"

step "Finding the entity for $EMAIL"
ENTITY_ID="$(vault write -format=json identity/lookup/entity alias_name="$EMAIL" \
  alias_mount_accessor="$ACCESSOR" 2>/dev/null | jq -r '.data.id // empty' || true)"
[ -n "$ENTITY_ID" ] || die "no entity alias for the OIDC sign-in. Sign in once at the oidc mount, then rerun."
echo "entity $ENTITY_ID"

step "Enrolling the entity on the TOTP method"
if [ "$REENROL" = 1 ]; then
  vault write identity/mfa/method/totp/admin-destroy method_id="$METHOD_ID" entity_id="$ENTITY_ID" >/dev/null
  echo "the old TOTP secret is destroyed"
fi
GEN="$(vault write -format=json identity/mfa/method/totp/admin-generate \
  method_id="$METHOD_ID" entity_id="$ENTITY_ID")" \
  || die "enrolment failed. If this entity is already enrolled, rerun with --reenrol."
QR_DIR="$(mktemp -d)"
trap 'rm -rf "$QR_DIR"' EXIT
printf '%s' "$GEN" | jq -r '.data.barcode' | base64 --decode >"$QR_DIR/totp.png"
unset GEN
[ -s "$QR_DIR/totp.png" ] || die "Vault returned no QR code."
open "$QR_DIR/totp.png" 2>/dev/null || echo "Open $QR_DIR/totp.png yourself."
read -rp "Scan the code into your authenticator app, then press Enter to delete it. "

step "Removing the trial enforcement"
if vault read "identity/mfa/login-enforcement/$TEST_ENFORCEMENT" >/dev/null 2>&1; then
  vault delete "identity/mfa/login-enforcement/$TEST_ENFORCEMENT" >/dev/null
  echo "$TEST_ENFORCEMENT removed"
else
  echo "$TEST_ENFORCEMENT is already gone"
fi
echo
echo "Done. Sign in to secrets.pdlab.dev and read back that Vault asks for the code."
