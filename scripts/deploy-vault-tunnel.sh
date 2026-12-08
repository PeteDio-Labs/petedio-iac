#!/usr/bin/env bash
# deploy-vault-tunnel.sh — run the cloudflared connector for secrets.pdlab.dev on LXC 223 (PET-947).
# Pedro runs it from the Mac, after the `vault` tunnel exists (Terraform apply on merge).
#
# WHY A SCRIPT. The tunnel token is a credential (PET-511), and Terraform would keep it in state.
# This reads it from the Cloudflare API with the key in kv/iac/cloudflare, and sends it on stdin
# into a 0600 file inside LXC 223. It never reaches argv, the repo or the screen.
#
# The connector is a systemd unit under its own user, so it cannot read Vault's key directory.
# It reads a public copy of Vault's certificate at /etc/cloudflared/vault-ca.crt and verifies the
# origin against it (the rule in environments/homelab/cloudflare-vault.tf). The script refreshes that copy on every run.
#
# This script is what makes the name public: until the connector runs, secrets.pdlab.dev answers
# with Cloudflare's error page. --stop takes the name offline again and keeps the unit installed.
#
#   Vault: $VAULT_TOKEN, else the macOS Keychain item $VAULT_TOKEN_KEYCHAIN_ITEM. Reads kv/iac/cloudflare.
#   pve03: ssh as root (default root@192.168.50.10), which runs `pct exec 223`. The key is
#          $PVE_SSH_KEY (default ~/.ssh/id_ed25519_proxmox_pedro).
#
# It ends by proving three things through the public name: the sign-in page answers, an
# administrative path answers 404 from the edge, and the userpass login answers 404 from the edge.
#
# Usage:
#   ./scripts/deploy-vault-tunnel.sh          # install or refresh the connector, then prove it
#   ./scripts/deploy-vault-tunnel.sh --stop   # stop the connector: the name goes offline
set -euo pipefail
umask 077

STOP=0
while [ $# -gt 0 ]; do
  case "$1" in
    --stop) STOP=1; shift ;;
    -h|--help) sed -n '2,24p' "$0"; exit 0 ;;
    *) printf 'unknown argument: %s\n' "$1" >&2; exit 2 ;;
  esac
done

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
PVE="${PVE_HOST:-root@192.168.50.10}"; VMID=223
TUNNEL_NAME="vault"; HOST="secrets.pdlab.dev"
VAULT_TOKEN_KEYCHAIN_ITEM="${VAULT_TOKEN_KEYCHAIN_ITEM:-vault-root-token}"
export VAULT_ADDR="${VAULT_ADDR:-https://192.168.50.223:8200}"
export VAULT_CACERT="${VAULT_CACERT:-$REPO_ROOT/environments/homelab/vault-ca.crt}"
PVE_SSH_KEY="${PVE_SSH_KEY:-$HOME/.ssh/id_ed25519_proxmox_pedro}"

step(){ printf '\n\033[1;36m== %s ==\033[0m\n' "$*"; }
die(){ printf '\033[1;31mABORT: %s\033[0m\n' "$*" >&2; exit 1; }
pve_ssh(){ if [ -f "$PVE_SSH_KEY" ]; then ssh -o BatchMode=yes -o IdentitiesOnly=yes -i "$PVE_SSH_KEY" "$@"; else ssh -o BatchMode=yes "$@"; fi; }
ct(){ pve_ssh "$PVE" "pct exec $VMID -- $1"; }

for t in ssh curl; do command -v "$t" >/dev/null || die "$t not in PATH."; done

if [ "$STOP" -eq 1 ]; then
  step "Stop the connector on LXC $VMID"
  ct "systemctl disable --now cloudflared-vault" >/dev/null || die "could not stop cloudflared-vault on LXC $VMID."
  S="$(ct "systemctl is-active cloudflared-vault" || true)"
  [ "$S" = "inactive" ] || die "cloudflared-vault reads '$S', not inactive."
  echo "cloudflared-vault is inactive. $HOST is offline."
  exit 0
fi

for t in vault jq; do command -v "$t" >/dev/null || die "$t not in PATH."; done
if [ -z "${VAULT_TOKEN:-}" ] && command -v security >/dev/null; then
  VAULT_TOKEN="$(security find-generic-password -s "$VAULT_TOKEN_KEYCHAIN_ITEM" -w 2>/dev/null || true)"
  export VAULT_TOKEN
fi
[ -n "${VAULT_TOKEN:-}" ] || die "no Vault token: set VAULT_TOKEN or the Keychain item $VAULT_TOKEN_KEYCHAIN_ITEM."

TMP="$(mktemp -d)"; trap 'rm -rf "$TMP"' EXIT

step "Read the tunnel token from Cloudflare"
CF_ACCT="$(vault kv get -field=account_id kv/iac/cloudflare)" || die "could not read account_id from kv/iac/cloudflare."
CF_TOK="$(vault kv get -field=api_token kv/iac/cloudflare)" || die "could not read api_token from kv/iac/cloudflare."
[ -n "$CF_TOK" ] || die "kv/iac/cloudflare holds an empty api_token."
printf 'header = "Authorization: Bearer %s"\n' "$CF_TOK" > "$TMP/cf-header"
unset CF_TOK
cf(){ curl -fsS -K "$TMP/cf-header" "https://api.cloudflare.com/client/v4/accounts/$CF_ACCT/$1"; }
cf "cfd_tunnel?name=$TUNNEL_NAME&is_deleted=false" > "$TMP/tunnels.json" || die "the Cloudflare tunnel list failed."
N="$(jq '.result | length' "$TMP/tunnels.json")"
[ "$N" = "1" ] || die "expected exactly one tunnel named $TUNNEL_NAME, read $N. Has the Terraform apply for PET-947 run?"
TID="$(jq -r '.result[0].id' "$TMP/tunnels.json")"
cf "cfd_tunnel/$TID/token" | jq -r '.result // empty' > "$TMP/tunnel-token" || die "the tunnel token read failed."
[ -s "$TMP/tunnel-token" ] || die "Cloudflare returned an empty tunnel token."
echo "read the token for tunnel $TUNNEL_NAME (not printed)"

step "Install cloudflared on LXC $VMID"
# Cloudflare publishes no trixie list, and 223 is Debian 13, so the bookworm list is the pin.
ct "sh -c 'set -e; mkdir -p /usr/share/keyrings /etc/cloudflared; curl -fsSL https://pkg.cloudflare.com/cloudflare-main.gpg -o /usr/share/keyrings/cloudflare-main.gpg; echo \"deb [signed-by=/usr/share/keyrings/cloudflare-main.gpg] https://pkg.cloudflare.com/cloudflared bookworm main\" > /etc/apt/sources.list.d/cloudflared.list; apt-get update -qq; DEBIAN_FRONTEND=noninteractive apt-get install -y -qq cloudflared'" >/dev/null \
  || die "the cloudflared install on LXC $VMID failed."
V="$(ct "cloudflared --version" | head -1)" || die "cloudflared does not run on LXC $VMID."
echo "installed: $V"

step "Place the connector's files"
ct "sh -c 'install -m 0644 /opt/vault/tls/vault.crt /etc/cloudflared/vault-ca.crt'" || die "could not copy Vault's public certificate."
ct "sh -c 'id cloudflared-vault >/dev/null 2>&1 || useradd --system --no-create-home --shell /usr/sbin/nologin cloudflared-vault'" || die "could not create the service user."
# The token travels on stdin into a 0600 root file that systemd reads, never as an argument.
{ printf 'TUNNEL_TOKEN='; cat "$TMP/tunnel-token"; echo; } | pve_ssh "$PVE" "pct exec $VMID -- sh -c 'umask 077; cat > /etc/cloudflared/vault.env'" || die "could not write the token file."
UNIT='[Unit]
Description=cloudflared for secrets.pdlab.dev (PET-947)
After=network-online.target vault.service
Wants=network-online.target

[Service]
EnvironmentFile=/etc/cloudflared/vault.env
ExecStart=/usr/bin/cloudflared --no-autoupdate tunnel run
User=cloudflared-vault
NoNewPrivileges=yes
Restart=on-failure
RestartSec=5

[Install]
WantedBy=multi-user.target'
printf '%s\n' "$UNIT" | pve_ssh "$PVE" "pct exec $VMID -- sh -c 'cat > /etc/systemd/system/cloudflared-vault.service'" || die "could not write the unit."
ct "systemctl daemon-reload" || die "daemon-reload failed."
ct "systemctl enable cloudflared-vault" >/dev/null 2>&1 || die "could not enable the unit."
ct "systemctl restart cloudflared-vault" || die "could not start cloudflared-vault."

step "Prove the connector and the name"
sleep 8
S="$(ct "systemctl is-active cloudflared-vault" || true)"
[ "$S" = "active" ] || die "cloudflared-vault reads '$S'. Read: pct exec $VMID -- journalctl -u cloudflared-vault -n 30"
echo "cloudflared-vault is active"
code(){ curl -sS -o /dev/null -w '%{http_code}' --max-time 20 "$@" || echo "000"; }
C1="$(code "https://$HOST/v1/sys/seal-status")"
C2="$(code "https://$HOST/v1/sys/init")"
C3="$(code -X POST -d '{}' "https://$HOST/v1/auth/userpass/login/x")"
echo "GET  /v1/sys/seal-status          -> $C1 (want 200)"
echo "GET  /v1/sys/init                 -> $C2 (want 404, the edge deny)"
echo "POST /v1/auth/userpass/login/x    -> $C3 (want 404, the edge deny)"
[ "$C1" = "200" ] || die "the public name did not reach Vault's seal-status."
[ "$C2" = "404" ] || die "the edge did not deny /v1/sys/init (read $C2). Take the name offline: $0 --stop"
[ "$C3" = "404" ] || die "the edge did not deny the userpass login (read $C3). Take the name offline: $0 --stop"
printf '\nDone. Sign in at https://%s/ui/ with method OIDC. No secret was printed.\n' "$HOST"
