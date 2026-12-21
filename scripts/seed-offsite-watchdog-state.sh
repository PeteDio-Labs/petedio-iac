#!/usr/bin/env bash
# seed-offsite-watchdog-state.sh — mint the MinIO service account that deploy-offsite-watchdog.yml
# uses for Terraform state, and store it in Vault at kv/services/aws-ci/offsite-watchdog-apply (PET-1004).
#
# The account reads and writes tfstate/offsite-watchdog/* only. It is not the shared kv/iac/minio
# key, which can overwrite any root's state. Run it once, on Pedro's word, on a host that reaches
# MinIO (221) and Vault: the Mac or claude-247. The apply role's grant must be applied first
# (vault-config offsite-watchdog-apply.tf), or the workflow's login answers 403.
#
# Without --rotate a present entry is kept and the script exits 0. With --rotate it mints a new
# account, reads it back, and only then removes the old one. No value reaches argv or the screen.
#
#   MinIO admin: $MINIO_ROOT_USER/$MINIO_ROOT_PASSWORD, else $MINIO_CREDS_FILE (two lines).
#   Vault token: $VAULT_TOKEN, else the macOS Keychain item vault-root-token.
#   Budget emails: $BUDGET_ALERT_EMAILS, comma-separated. The root declares the list with no default and
#   a public repository must not hold the addresses, so the entry carries them as budget_alert_emails.
set -euo pipefail
umask 077
ROTATE=0
case "${1:-}" in --rotate) ROTATE=1 ;; "") ;; *) echo "usage: $0 [--rotate]" >&2; exit 2 ;; esac
REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
export VAULT_ADDR="${VAULT_ADDR:-https://192.168.50.223:8200}"
export VAULT_CACERT="${VAULT_CACERT:-$REPO_ROOT/environments/homelab/vault-ca.crt}"
MINIO_ENDPOINT="${MINIO_ENDPOINT:-http://192.168.50.221:9000}"
MINIO_CREDS_FILE="${MINIO_CREDS_FILE:-$HOME/petedio/.secrets/minio-221.txt}"
KV="kv/services/aws-ci/offsite-watchdog-apply"
die(){ echo "ABORT: $*" >&2; exit 1; }
for t in vault jq mc; do command -v "$t" >/dev/null || die "$t not in PATH."; done
if [ -z "${VAULT_TOKEN:-}" ] && command -v security >/dev/null; then
  if [ "${VAULT_ALLOW_KEYCHAIN_ROOT:-}" = 1 ]; then
    VAULT_TOKEN="$(security find-generic-password -s vault-root-token -w 2>/dev/null || true)"
  else
    echo "PET-1060: scripts no longer read the saved root token from the Keychain by default. Set VAULT_TOKEN to a tagged token from scripts/mint-root-change-token.sh, or set VAULT_ALLOW_KEYCHAIN_ROOT=1 for this run." >&2
  fi
fi
[ -n "${VAULT_TOKEN:-}" ] || die "export VAULT_TOKEN first."; export VAULT_TOKEN
vault token lookup >/dev/null 2>&1 || die "the Vault token does not work. Run scripts/pet-secrets doctor."
MU="${MINIO_ROOT_USER:-}"; MP="${MINIO_ROOT_PASSWORD:-}"
if [ -z "$MU" ] && [ -r "$MINIO_CREDS_FILE" ]; then MU="$(sed -n 1p "$MINIO_CREDS_FILE")"; MP="$(sed -n 2p "$MINIO_CREDS_FILE")"; fi
[ -n "$MU" ] && [ -n "$MP" ] || die "no MinIO admin credentials."
T="$(mktemp -d)"; trap 'rm -rf "$T"' EXIT
export MC_CONFIG_DIR="$T/mc"
# The admin pair reaches mc as an environment value, not argv, and mc has no prompt to fail on.
# printf is a shell builtin and jq reads stdin, so neither password appears in any argv.
MU_ENC="$(printf '%s' "$MU" | jq -Rr '@uri')"; MP_ENC="$(printf '%s' "$MP" | jq -Rr '@uri')"
MC_HOST_adm="http://${MU_ENC}:${MP_ENC}@${MINIO_ENDPOINT#http://}"; export MC_HOST_adm
mc admin info adm >/dev/null 2>&1 || die "could not reach MinIO at $MINIO_ENDPOINT as the admin."

# Prove the path state before a write: a 403 and an absent path both exit 2 on `vault kv get`.
[ -n "${BUDGET_ALERT_EMAILS:-}" ] || die "export BUDGET_ALERT_EMAILS (comma-separated) first."
EMAILS_JSON="$(printf '%s' "$BUDGET_ALERT_EMAILS" | jq -Rc 'split(",")|map(gsub("^ +| +$";""))|map(select(length>0))')"
[ "$(printf '%s' "$EMAILS_JSON" | jq 'length')" -gt 0 ] || die "BUDGET_ALERT_EMAILS holds no address."
ver=0; old=""; have_emails=""
if vault kv get -format=json "$KV" > "$T/cur.json" 2>"$T/err"; then
  [ "$(jq '.data.data // null | type' "$T/cur.json")" = '"object"' ] || die "$KV's current version is deleted. Undelete it first."
  ver="$(jq -r '.data.metadata.version' "$T/cur.json")"; old="$(jq -r '.data.data.minio_access_key // empty' "$T/cur.json")"; have_emails="$(jq -r '.data.data.budget_alert_emails // empty' "$T/cur.json")"
elif vault kv metadata get "$KV" >/dev/null 2>"$T/err"; then die "the token sees $KV but cannot read its data."
elif grep -q '^No value found at ' "$T/err"; then ver=0
else die "reading $KV failed: $(head -c 200 "$T/err")"; fi
if [ "$ver" -gt 0 ] && [ -n "$old" ] && [ "$ROTATE" -eq 0 ]; then
  if [ "$have_emails" = "$EMAILS_JSON" ]; then echo "$KV already holds the key and the addresses (version $ver). Nothing to do."; exit 0; fi
  printf '%s' "$EMAILS_JSON" | vault kv patch -cas="$ver" "$KV" budget_alert_emails=- >/dev/null || die "could not add the addresses to $KV."
  [ "$(vault kv get -field=budget_alert_emails "$KV")" = "$EMAILS_JSON" ] || die "read-back of the addresses does not match."
  echo "$KV keeps its MinIO account; budget_alert_emails set ($(printf '%s' "$EMAILS_JSON" | jq 'length') address(es), values not shown)."; exit 0
fi

printf '{"Version":"2012-10-17","Statement":[{"Effect":"Allow","Action":["s3:ListBucket","s3:GetBucketLocation"],"Resource":["arn:aws:s3:::tfstate"]},{"Effect":"Allow","Action":["s3:GetObject","s3:PutObject","s3:DeleteObject"],"Resource":["arn:aws:s3:::tfstate/offsite-watchdog/*"]}]}' > "$T/policy.json"
mc admin user svcacct add --policy "$T/policy.json" --json adm "$MU" > "$T/key.json"
acc="$(jq -r '.accessKey // empty' "$T/key.json")"; [ -n "$acc" ] && [ -n "$(jq -r '.secretKey // empty' "$T/key.json")" ] || die "could not parse the new MinIO service account."
jq --argjson e "$EMAILS_JSON" '{minio_access_key: .accessKey, minio_secret_key: .secretKey, budget_alert_emails: ($e|tojson)}' "$T/key.json" > "$T/data.json"
if [ "$ver" -eq 0 ]; then vault kv put -cas=0 "$KV" @"$T/data.json" >/dev/null || { mc admin user svcacct rm adm "$acc" >/dev/null 2>&1; die "Vault write failed; the new MinIO account $acc was removed."; }
else vault kv put -cas="$ver" "$KV" @"$T/data.json" >/dev/null || { mc admin user svcacct rm adm "$acc" >/dev/null 2>&1; die "Vault write failed or the path changed; the new MinIO account $acc was removed."; }; fi
[ "$(vault kv get -field=minio_access_key "$KV")" = "$acc" ] || die "Vault read-back does not match. Stop; do not revoke anything."
echo "stored in $KV and read back: minio_access_key $(printf '%s' "$acc" | wc -c | tr -d ' ') characters (values not shown)"
if [ -n "$old" ] && [ "$old" != "$acc" ]; then mc admin user svcacct rm adm "$old" >/dev/null 2>&1 && echo "removed the old service account" || echo "could not remove the old service account; remove it by hand"; fi
echo "Next: dispatch deploy-offsite-watchdog.yml on main and tap lab-write."
