#!/usr/bin/env bash
# seed-collector-237-approle.sh — place the ssh-collector-237 AppRole credentials on 237 (PET-770, PET-771).
#
# WHY: proof 1 of the SSH CA canary needs 237 to sign an `inventory-read` certificate. 237 has no
# Vault token and no vault CLI, and the working agreement forbids placing a credential by hand.
# This script mints one secret_id and writes it with the role_id to /etc/ssh-collector/ on 237.
#
# Run it on the Mac, on Pedro's word (PET-511), after scripts/apply-vault-config.sh has created the
# ssh-collector-237 role (auth.tf). The role is bound to 237's /32, so a copy of the secret_id
# fails anywhere else.
#
#   Vault token: $VAULT_TOKEN, a tagged token from scripts/mint-root-change-token.sh (PET-1060).
#   237 access:  ssh as root@192.168.50.237. Set COLLECTOR_SSH_KEY to use a specific key.
#
# THE SECRET_ID TRAVELS ON STDIN ONLY. It is never an argument and never printed. It lands in
# /etc/ssh-collector/secret_id (root, mode 0600). The proof logs in on 237 with curl, reads the
# token's policies from the response, checks that the token can sign inventory-read and nothing
# else, and revokes the token.
#
# IDEMPOTENT: when 237 already logs in, this script changes nothing. Pass --rotate to mint a new
# secret_id, prove it, swap it in and destroy the old one by its accessor.
#
# Usage:
#   ./scripts/seed-collector-237-approle.sh [--rotate]
set -euo pipefail
umask 077

ROTATE=0
for arg in "$@"; do
  case "$arg" in
    --rotate) ROTATE=1 ;;
    -h|--help) sed -n '2,22p' "$0"; exit 0 ;;
    *) printf 'unknown argument: %s (try --help)\n' "$arg" >&2; exit 2 ;;
  esac
done

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
HOMELAB="$(cd "$SCRIPT_DIR/.." && pwd)/environments/homelab"
export VAULT_ADDR="${VAULT_ADDR:-https://192.168.50.223:8200}"
export VAULT_CACERT="${VAULT_CACERT:-$HOMELAB/vault-ca.crt}"

HOST="${COLLECTOR_HOST:-root@192.168.50.237}"
SSH_KEY="${COLLECTOR_SSH_KEY:-}"
DEST="${COLLECTOR_CRED_DIR:-/etc/ssh-collector}"
HOST_VAULT_ADDR="${COLLECTOR_HOST_VAULT_ADDR:-https://192.168.50.223:8200}"
ROLE=ssh-collector-237
POLICY=ssh-sign-inventory-read
SIGN_PATH=ssh-client-signer/sign/inventory-read

die()  { printf '\033[31mERROR\033[0m %s\n' "$*" >&2; exit 1; }
step() { printf '\n\033[1m==> %s\033[0m\n' "$*"; }

as_host() {
  local opts=(-o ConnectTimeout=8 -o BatchMode=yes)
  [ -z "$SSH_KEY" ] || opts+=(-o IdentitiesOnly=yes -i "$SSH_KEY")
  ssh "${opts[@]}" "$HOST" "$1"
}

# The proof, run on 237 with curl. $1 is "" for the live files and ".new" for the staged ones.
# The login body comes from files on stdin of curl (--data @-), so no secret is an argument. It
# prints the policies and exits 0 only when they are exactly [default ssh-sign-inventory-read]
# and the token revokes.
proof_cmd() {
  printf %s "cd $DEST && body=\$(printf '{\"role_id\":\"%s\",\"secret_id\":\"%s\"}' \"\$(cat role_id$1)\" \"\$(cat secret_id$1)\") && \
r=\$(printf %s \"\$body\" | curl -sS --cacert $DEST/vault-ca.crt --data @- $HOST_VAULT_ADDR/v1/auth/approle/login) || { echo login=unreachable; exit 1; }; \
t=\$(printf %s \"\$r\" | sed -n 's/.*\"client_token\":\"\\([^\"]*\\)\".*/\\1/p'); [ -n \"\$t\" ] || { echo login=refused; exit 1; }; \
p=\$(printf %s \"\$r\" | tr -d ' \\n' | sed -n 's/.*\"token_policies\":\\[\\([^]]*\\)\\].*/\\1/p' | tr -d '\"' | tr ',' ' '); \
curl -sS --cacert $DEST/vault-ca.crt -o /dev/null -w '%{http_code}' -X POST -H \"X-Vault-Token: \$t\" $HOST_VAULT_ADDR/v1/auth/token/revoke-self | grep -q '^204$' || { echo revoke=failed; exit 1; }; \
echo login=ok policies=[\$p]; [ \"\$p\" = 'default $POLICY' ]"
}

run_proof() {
  local rc=0
  PROOF_OUT="$(as_host "$(proof_cmd "$1")")" || rc=$?
  [ "$rc" -ne 255 ] || die "SSH to $HOST failed during the proof (exit 255). Nothing was proved."
  return "$rc"
}

destroy_accessor() {
  local err
  if err="$(vault write "auth/approle/role/$ROLE/secret-id-accessor/destroy" secret_id_accessor="$1" 2>&1 >/dev/null)"; then echo destroyed
  elif printf '%s' "$err" | grep -q 'failed to find accessor entry'; then echo absent
  else echo failed; fi
}

for t in vault jq ssh; do command -v "$t" >/dev/null || die "$t not in PATH"; done
[ -f "$VAULT_CACERT" ] || die "VAULT_CACERT not found at '$VAULT_CACERT'."
[ -n "${VAULT_TOKEN:-}" ] || die "set VAULT_TOKEN (scripts/mint-root-change-token.sh). This script does not prompt."
export VAULT_TOKEN
vault token lookup >/dev/null 2>&1 || die "Vault rejected the token, or $VAULT_ADDR is unreachable."

step "Checking $HOST"
as_host "command -v curl >/dev/null" || die "Cannot reach $HOST, or it has no curl."

step "Checking what 237 holds already"
HAVE=0; OLD_ACCESSOR=""
if as_host "test -e $DEST/role_id || test -e $DEST/secret_id"; then
  HAVE=1
  if run_proof ""; then
    echo "  $PROOF_OUT"
    if [ "$ROTATE" -eq 0 ]; then echo "  237 already logs in as $ROLE. Nothing to do; pass --rotate to replace the secret_id."; exit 0; fi
  else
    echo "  ${PROOF_OUT:-no output}"
    [ "$ROTATE" -eq 1 ] || die "$DEST holds files that fail the proof above. Re-run with --rotate to replace them."
  fi
  OLD_ACCESSOR="$(as_host "if test -e $DEST/secret_id_accessor; then cat $DEST/secret_id_accessor; fi")"
fi

step "Checking the $ROLE role"
ROLE_JSON="$(vault read -format=json "auth/approle/role/$ROLE" 2>/dev/null)" \
  || die "auth/approle/role/$ROLE does not exist. Apply vault-config first: ./scripts/apply-vault-config.sh"
[ "$(jq -r '.data.token_policies|sort|join(",")' <<<"$ROLE_JSON")" = "$POLICY" ] \
  || die "$ROLE's token_policies are not exactly [$POLICY]. Check vault-config before minting."
[ "$(jq -r '.data.secret_id_bound_cidrs|join(",")' <<<"$ROLE_JSON")" = "192.168.50.237/32" ] \
  || die "$ROLE's secret_id_bound_cidrs are not exactly 237's /32. Check vault-config before minting."
unset ROLE_JSON
ROLE_ID="$(vault read -field=role_id "auth/approle/role/$ROLE/role-id")"
[ -n "$ROLE_ID" ] || die "Vault returned no role_id for $ROLE."

SECRET_ID=""; ACCESSOR=""; STAGED=0; PROVEN=0
cleanup_unproven() {
  [ "$PROVEN" -eq 1 ] && return 0
  [ "$STAGED" -eq 0 ] || as_host "rm -f $DEST/role_id.new $DEST/secret_id.new $DEST/secret_id_accessor.new" || true
  if [ -n "$ACCESSOR" ]; then
    vault write "auth/approle/role/$ROLE/secret-id-accessor/destroy" secret_id_accessor="$ACCESSOR" >/dev/null 2>&1 \
      && echo "  Destroyed the unproven secret_id (accessor $ACCESSOR)." >&2 \
      || echo "  Could not destroy accessor $ACCESSOR. Run: vault write auth/approle/role/$ROLE/secret-id-accessor/destroy secret_id_accessor=$ACCESSOR" >&2
  fi
}
trap cleanup_unproven EXIT

step "Minting a secret_id for $ROLE"
MINT_JSON="$(vault write -format=json -f "auth/approle/role/$ROLE/secret-id" metadata='{"host":"237","pet":"PET-770"}')"
SECRET_ID="$(jq -r '.data.secret_id // empty' <<<"$MINT_JSON")"
ACCESSOR="$(jq -r '.data.secret_id_accessor // empty' <<<"$MINT_JSON")"
unset MINT_JSON
[ -n "$SECRET_ID" ] && [ -n "$ACCESSOR" ] || die "vault write did not return both a secret_id and its accessor."
echo "  accessor $ACCESSOR"

step "Staging in $DEST on 237 (stdin only)"
as_host "mkdir -p $DEST && chmod 700 $DEST"
STAGED=1
# The CA is public. The proof and the collector verify Vault's certificate with it.
as_host "umask 0133 && cat > $DEST/vault-ca.crt" <"$VAULT_CACERT"
printf '%s' "$ROLE_ID" | as_host "umask 0177 && cat > $DEST/role_id.new"
printf '%s' "$SECRET_ID" | as_host "umask 0177 && cat > $DEST/secret_id.new"
unset SECRET_ID
printf '%s' "$ACCESSOR" | as_host "umask 0177 && cat > $DEST/secret_id_accessor.new"
for f in role_id secret_id; do
  read -r LEN MODE OWNER <<<"$(as_host "stat -c '%s %a %U' $DEST/$f.new")"
  [ "${LEN:-0}" -gt 0 ] && [ "$MODE" = "600" ] && [ "$OWNER" = "root" ] || die "$DEST/$f.new is $LEN bytes, mode $MODE, owner $OWNER. Expected non-empty, 600, root."
  echo "  $f.new: $LEN bytes, mode $MODE, $OWNER."
done

step "Proving the staged login from 237"
run_proof ".new" || die "The login on 237 failed: ${PROOF_OUT:-no output}"
echo "  $PROOF_OUT"
PROVEN=1

step "Swapping the proven files into place"
as_host "cd $DEST && mv -f role_id.new role_id && mv -f secret_id.new secret_id && mv -f secret_id_accessor.new secret_id_accessor"
run_proof "" || die "The swapped files fail the proof: ${PROOF_OUT:-no output}"
echo "  $PROOF_OUT"

if [ "$HAVE" -eq 1 ] && [ -n "$OLD_ACCESSOR" ] && [ "$OLD_ACCESSOR" != "$ACCESSOR" ]; then
  step "Destroying the replaced secret_id"
  case "$(destroy_accessor "$OLD_ACCESSOR")" in
    destroyed|absent) echo "  done." ;;
    *) die "Vault refused to destroy accessor $OLD_ACCESSOR. Destroy it by hand: vault write auth/approle/role/$ROLE/secret-id-accessor/destroy secret_id_accessor=$OLD_ACCESSOR" ;;
  esac
fi

step "Next"
echo "  Record accessor $ACCESSOR on PET-770. Then run proof 1 from 237 as the inventory role (docs/runbooks/ssh-ca.md)."
echo "  To take the access back: vault write auth/approle/role/$ROLE/secret-id-accessor/destroy secret_id_accessor=$ACCESSOR"
