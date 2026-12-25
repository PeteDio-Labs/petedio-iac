#!/usr/bin/env bash
# seed-ollama-proxy.sh: give the Ollama token door on CT 246 its bearer token (PET-965). Pedro runs it
# on the Mac, or a Mac session runs it when Pedro asks in that session's chat.
#
# WHAT IT WRITES
#   kv/services/ollama-proxy   token   one bearer, minted only when the path is absent
#   /etc/ollama-proxy/token.map on ollama-246, then it reloads nginx
# It never prints the token, and the token never appears in an argument list.
#
# Run first: ollama/configure-ollama-proxy-246.yml (lab-action playbook_apply).
# Usage:
#   ./scripts/seed-ollama-proxy.sh            # create if absent, then place
#   ./scripts/seed-ollama-proxy.sh --rotate   # mint a new token, then place it
#
#   Vault token: $VAULT_TOKEN, else the macOS Keychain item when VAULT_ALLOW_KEYCHAIN_ROOT=1 (PET-1060).
set -euo pipefail
umask 077

ROTATE=0
case "${1:-}" in
  '') ;;
  --rotate) ROTATE=1 ;;
  -h|--help) sed -n '2,17p' "$0"; exit 0 ;;
  *) printf 'unknown argument: %s\n' "$1" >&2; exit 2 ;;
esac

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
KV_PATH="kv/services/ollama-proxy"
HOST="${OLLAMA_PROXY_HOST:-192.168.50.246}"
SSH_KEY="${OLLAMA_PROXY_SSH_KEY:-$HOME/.ssh/id_ed25519_ansible}"
VAULT_TOKEN_KEYCHAIN_ITEM="${VAULT_TOKEN_KEYCHAIN_ITEM:-vault-root-token}"
export VAULT_ADDR="${VAULT_ADDR:-https://192.168.50.223:8200}"
export VAULT_CACERT="${VAULT_CACERT:-$REPO_ROOT/environments/homelab/vault-ca.crt}"

die(){ printf 'ABORT: %s\n' "$*" >&2; exit 1; }
for t in vault openssl ssh curl; do command -v "$t" >/dev/null || die "$t not in PATH."; done # lint-ok: a tool check, not a download
if [ -z "${VAULT_TOKEN:-}" ] && command -v security >/dev/null && [ "${VAULT_ALLOW_KEYCHAIN_ROOT:-}" = 1 ]; then
  VAULT_TOKEN="$(security find-generic-password -s "$VAULT_TOKEN_KEYCHAIN_ITEM" -w 2>/dev/null || true)"
fi
[ -n "${VAULT_TOKEN:-}" ] || die "no VAULT_TOKEN. Export a tagged token from scripts/mint-root-change-token.sh, then run this again."
export VAULT_TOKEN
vault token lookup >/dev/null 2>&1 || die "the Vault token is invalid, or Vault is sealed."

on_host(){ ssh -i "$SSH_KEY" -o BatchMode=yes -o ConnectTimeout=10 "root@$HOST" "$@"; }
on_host 'test -f /etc/nginx/conf.d/ollama-proxy.conf' || die "the proxy is not installed on $HOST. Apply ollama/configure-ollama-proxy-246.yml first."

# Read first: only a "no value" answer may create. Any other failure stops, so a bad read never mints.
if ERR="$(vault kv get -field=token "$KV_PATH" 2>&1 >/dev/null)"; then
  PRESENT=1
else
  case "$ERR" in *"No value found"*) PRESENT=0 ;; *) die "could not read $KV_PATH." ;; esac
fi
if [ "$PRESENT" = 0 ]; then
  openssl rand -hex 32 | tr -d '\n' | vault kv put -cas=0 "$KV_PATH" token=- >/dev/null || die "vault could not create $KV_PATH."
  echo "minted a token at $KV_PATH"
elif [ "$ROTATE" = 1 ]; then
  openssl rand -hex 32 | tr -d '\n' | vault kv put "$KV_PATH" token=- >/dev/null || die "vault could not rotate $KV_PATH."
  echo "rotated the token at $KV_PATH"
else
  echo "kept the token at $KV_PATH"
fi
TOKEN="$(vault kv get -field=token "$KV_PATH")"
[[ "$TOKEN" =~ ^[0-9a-f]{64}$ ]] || die "the token read back is not 64 hex characters."

# If nginx refuses the new map, the old one goes back, so a later reload or reboot still starts.
printf '"Bearer %s" 1;\n' "$TOKEN" | on_host 'set -e; umask 077; cd /etc/ollama-proxy
  cat > token.map.new
  cp -p token.map token.map.old
  mv token.map.new token.map
  if ! nginx -t; then mv token.map.old token.map; exit 1; fi
  rm token.map.old
  systemctl reload nginx' \
  || die "could not place the token on $HOST."

# Prove both sides of the door. The header goes to curl on stdin, never in argv.
# nginx takes a moment to reload, and the old workers still refuse the new key, so each port gets a few tries.
for port in 11444 11445; do
  for try in 1 2 3 4 5 6 7 8 9 10; do
    bare="$(curl -s -o /dev/null -w '%{http_code}' --max-time 15 "http://$HOST:$port/api/version" || true)"
    with="$(printf 'header = "Authorization: Bearer %s"\n' "$TOKEN" | curl -s -K - -o /dev/null -w '%{http_code}' --max-time 15 "http://$HOST:$port/api/version" || true)"
    [ "$bare" = 401 ] && [ "$with" = 200 ] && break
    # A door that opens with no key is a fault, not a slow reload.
    [ "$bare" = 200 ] && break
    [ "$try" = 10 ] || sleep 1
  done
  echo "port $port: without a token $bare, with the token $with (try $try)"
  [ "$bare" = 401 ] && [ "$with" = 200 ] || die "port $port did not answer 401 without and 200 with."
done
unset TOKEN
