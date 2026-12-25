#!/usr/bin/env bash
# deploy-uptime-kuma.sh — resolve the Uptime Kuma admin credentials from Vault and
# run services/configure-pete-pi.yml against Pete-Pi (PET-300).
#
# Operator run. Manual-validation-first (standing convention, PET-266): this script
# IS the manual-deploy proof; nothing is wired to CD-on-merge until a run is green.
#
# CREDENTIAL FLOW
#   kv/services/uptime-kuma  admin_user / admin_password
#     * CREATED here on first run under the Keychain root token, because the ansible
#       AppRole policy grants read on kv/data/services/* and deliberately not write.
#     * READ on every run under the ansible AppRole, like every other deploy.
#   The password is ALSO mirrored into the macOS Keychain. That is not belt-and-
#   braces: sealing Vault is one of the faults this study injects, and the operator
#   needs the monitoring UI most precisely while Vault is sealed. Same reasoning
#   that keeps Vault's own unseal key in the Keychain and not in Vault.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
HOMELAB="$REPO_ROOT/environments/homelab"
SECRETS="${SECRETS_DIR:-$REPO_ROOT/.secrets}"
ANSIBLE_DIR="$REPO_ROOT/ansible"

export VAULT_ADDR="${VAULT_ADDR:-https://192.168.50.223:8200}"
export VAULT_CACERT="${VAULT_CACERT:-$HOMELAB/vault-ca.crt}"

KUMA_PATH="kv/services/uptime-kuma"
KC_SERVICE="uptime-kuma-admin"
KC_ACCOUNT="pete-pi"

step(){ printf '\n\033[1;36m== %s ==\033[0m\n' "$*"; }
die(){ printf '\033[1;31mABORT: %s\033[0m\n' "$*" >&2; exit 1; }
for t in vault ansible-playbook python3 security; do
  command -v "$t" >/dev/null || die "$t not in PATH"
done
[ -f "$SECRETS/ansible.role_id" ] && [ -f "$SECRETS/ansible.secret_id" ] \
  || die "ansible AppRole creds not in $SECRETS."

step "Vault: log in as the ansible AppRole"
RID="$(cat "$SECRETS/ansible.role_id")"; SID="$(cat "$SECRETS/ansible.secret_id")"
AN_TOKEN="$(printf '{"role_id":"%s","secret_id":"%s"}' "$RID" "$SID" \
  | vault write -field=token auth/approle/login - 2>/dev/null)" || die "AppRole login failed."

# The AppRole reads the secret on every run. Only the first run, which seeds it,
# needs a writer token: $VAULT_TOKEN, else the Keychain root token on opt-in (PET-1060),
# because the AppRole cannot write kv/services/*.
step "Vault: check whether the admin secret exists yet"
if ! VAULT_TOKEN="$AN_TOKEN" vault kv get "$KUMA_PATH" >/dev/null 2>&1; then
  step "Vault: seeding $KUMA_PATH (first run)"
  ROOT_TOKEN="${VAULT_TOKEN:-}"
  if [ -z "$ROOT_TOKEN" ]; then
    [ "${VAULT_ALLOW_KEYCHAIN_ROOT:-}" = 1 ] || die "first run needs a token that can write $KUMA_PATH. PET-1060: scripts no longer read the saved root token from the Keychain by default. Set VAULT_TOKEN to a tagged token from scripts/mint-root-change-token.sh, or set VAULT_ALLOW_KEYCHAIN_ROOT=1 for this run."
    ROOT_TOKEN="$(security find-generic-password -s vault-root-token -a vault-223 -w 2>/dev/null)" \
      || die "first run needs the Vault root token in the Keychain (service vault-root-token, account vault-223)."
  fi
  # 32 URL-safe chars. Generated here and never printed.
  NEW_PW="$(python3 -c 'import secrets;print(secrets.token_urlsafe(24))')"
  VAULT_TOKEN="$ROOT_TOKEN" vault kv put "$KUMA_PATH" \
    admin_user="pedro" admin_password="$NEW_PW" >/dev/null \
    || die "could not write $KUMA_PATH"
  unset ROOT_TOKEN
  security add-generic-password -U -s "$KC_SERVICE" -a "$KC_ACCOUNT" -w "$NEW_PW" \
    || die "could not mirror the password into the Keychain"
  unset NEW_PW
  echo "  seeded, and mirrored into the Keychain."
else
  echo "  already present — reusing it."
fi

step "Vault: resolve the admin credentials"
KUMA_USER="$(VAULT_TOKEN="$AN_TOKEN" vault kv get -field=admin_user "$KUMA_PATH")" \
  || die "cannot read $KUMA_PATH field 'admin_user'."
KUMA_PW="$(VAULT_TOKEN="$AN_TOKEN" vault kv get -field=admin_password "$KUMA_PATH")" \
  || die "cannot read $KUMA_PATH field 'admin_password'."

# The pete-bot bearer is OPTIONAL here and required by nothing else: absent, the run
# provisions monitors and no channel, exactly as it did before PET-374. Present, every
# monitor gets it and the provisioner fails on any monitor left unattached.
#
# It lives at kv/services/pete-bot because pete-bot owns it — seed it with
# scripts/seed-pete-bot-vault.sh, not by hand here.
KUMA_BEARER="$(VAULT_TOKEN="$AN_TOKEN" vault kv get -field=alert_bearer_token kv/services/pete-bot 2>/dev/null || true)"
if [ -n "$KUMA_BEARER" ]; then
  echo "  alert channel: pete-bot — monitors will DM Pedro"
else
  echo "  alert channel: no bearer at kv/services/pete-bot — monitors will alert NOBODY (PET-374)"
fi

# The backup-health push tokens are OPTIONAL too. Absent, no backups-<node> monitor is
# declared. Present, each goes to Ansible in a 0600 file, never in argv (PET-529).
# Mint them with scripts/seed-backup-health-vault.sh.
PUSH_VARS="$(mktemp)"
chmod 600 "$PUSH_VARS"
trap 'rm -f "$PUSH_VARS"' EXIT
VAULT_TOKEN="$AN_TOKEN" vault kv get -format=json kv/services/backup-health 2>/dev/null \
  | python3 -c '
import json, sys
try:
    tokens = json.load(sys.stdin)["data"]["data"]
except Exception:
    tokens = {}
json.dump({"uptime_kuma_backup_push_tokens": tokens}, open(sys.argv[1], "w"))
names = ", ".join("backups-" + n for n in sorted(tokens))
print("  backup push monitors: " + (names or "none, no tokens at kv/services/backup-health"))
' "$PUSH_VARS"

# Keep the Keychain mirror in step with Vault if the password was rotated there.
security add-generic-password -U -s "$KC_SERVICE" -a "$KC_ACCOUNT" -w "$KUMA_PW" 2>/dev/null || true

# The email channel is OPTIONAL (PET-926): all three fields or none. They join the 0600 file.
# Pedro types them into kv/services/kuma-email (PET-1355). The older fields on uptime-kuma still
# count. Only "No value found" means absent: any other failed read stops the deploy.
MAIL_PATH="kv/services/kuma-email"
if ! MAIL_ERR="$(VAULT_TOKEN="$AN_TOKEN" vault kv get "$MAIL_PATH" 2>&1 >/dev/null)"; then
  case "$MAIL_ERR" in *"No value found"*) MAIL_PATH="$KUMA_PATH" ;; *) die "could not read $MAIL_PATH." ;; esac
fi
VAULT_TOKEN="$AN_TOKEN" vault kv get -format=json "$MAIL_PATH" \
  | python3 -c '
import json, sys
data = json.load(sys.stdin)["data"]["data"]
smtp = [str(data.get(k, "")).strip() for k in ("smtp_user", "smtp_password", "email_to")]
if (sys.argv[2].endswith("/kuma-email") or any(smtp)) and not all(smtp):
    sys.exit(sys.argv[2] + " holds only part of smtp_user, smtp_password and email_to.")
smtp[1] = "".join(smtp[1].split())  # Gmail shows four groups.
with open(sys.argv[1]) as f:
    extra = json.load(f)
extra.update(zip(("uptime_kuma_smtp_user", "uptime_kuma_smtp_password", "uptime_kuma_email_to"), smtp))
with open(sys.argv[1], "w") as f:
    json.dump(extra, f)
print("  email channel: " + ("on" if all(smtp) else "off, not seeded"))
' "$PUSH_VARS" "$MAIL_PATH" || die "could not read the email fields from $MAIL_PATH."

step "Ansible: services/configure-pete-pi.yml"
cd "$ANSIBLE_DIR"
ansible-playbook playbooks/services/configure-pete-pi.yml \
  -e "uptime_kuma_admin_user=$KUMA_USER" \
  -e "uptime_kuma_admin_password=$KUMA_PW" \
  -e "uptime_kuma_pete_bot_bearer=$KUMA_BEARER" \
  -e "@$PUSH_VARS" \
  "$@"

step "Done"
cat <<'EOF'
  UI            http://192.168.50.4:3001
  Credentials   Vault kv/services/uptime-kuma (admin_user / admin_password)
                mirrored: security find-generic-password -s uptime-kuma-admin -a pete-pi -w
EOF
