#!/usr/bin/env bash
# seed-kuma-email.sh: give Uptime Kuma the Gmail sign-in for its email channel (PET-926).
# Pedro runs it, or a host session on his word (PET-511).
#
#   VAULT_TOKEN=<token> ./scripts/seed-kuma-email.sh
#
# It asks for the sending address, a Gmail app password and the address to email, then adds
# smtp_user, smtp_password and email_to as the whole record kv/services/kuma-email, the one the
# Kuma deploy reads first. Vault's web form writes the same record with no script (PET-1355).
# The password is read without echo and reaches Vault on stdin, never in argv.
# Then run scripts/deploy-uptime-kuma.sh.
set -euo pipefail
set +x

REPO_ROOT="$(cd "$(dirname "$0")/.." && pwd)"
export VAULT_ADDR="${VAULT_ADDR:-https://192.168.50.223:8200}"
export VAULT_CACERT="${VAULT_CACERT:-$REPO_ROOT/environments/homelab/vault-ca.crt}"
KV_PATH="kv/services/kuma-email"

die() { printf 'ABORT: %s\n' "$*" >&2; exit 1; }

[ -n "${VAULT_TOKEN:-}" ] || die "set VAULT_TOKEN to a token that may patch $KV_PATH."
command -v vault >/dev/null || die "vault is not installed."
command -v python3 >/dev/null || die "python3 is not installed."
vault kv get -field=admin_user "$KV_PATH" >/dev/null || die "cannot read $KV_PATH. Run scripts/deploy-uptime-kuma.sh once first."

printf 'Sending Gmail address: ' >&2; IFS= read -r SMTP_USER
printf 'Gmail app password (hidden): ' >&2; IFS= read -rs SMTP_PASSWORD; printf '\n' >&2
printf 'Send alerts to: ' >&2; IFS= read -r EMAIL_TO
SMTP_PASSWORD="${SMTP_PASSWORD// /}"
[ -n "$SMTP_USER" ] && [ -n "$SMTP_PASSWORD" ] && [ -n "$EMAIL_TO" ] || die "all three values are required."

# printf is a shell builtin, so the values never appear in a process list.
printf '%s\0%s\0%s' "$SMTP_USER" "$SMTP_PASSWORD" "$EMAIL_TO" \
  | python3 -c 'import json, sys
print(json.dumps(dict(zip(("smtp_user", "smtp_password", "email_to"), sys.stdin.read().split("\0")))))' \
  | vault kv put "$KV_PATH" - >/dev/null || die "could not write $KV_PATH."
unset SMTP_PASSWORD

stored="$(vault kv get -format=json "$KV_PATH" | python3 -c 'import json, sys
d = json.load(sys.stdin)["data"]["data"]
print(sum(1 for k in ("smtp_user", "smtp_password", "email_to") if d.get(k)))')"
[ "$stored" = 3 ] || die "read back $stored of 3 fields."
echo "OK: read back 3 of 3 fields at $KV_PATH."
