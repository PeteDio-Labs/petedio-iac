#!/usr/bin/env bash
# seed-otto-approle.sh — mint a secret_id for the otto-pete-ai AppRole and deliver it, with the
# role_id, to Otto's secrets folder on Pete-AI (PET-1228).
#
# WHY: Otto, the Claude session on Pete-AI (Pedro's Windows laptop), has no Vault login. PET-1211 needs
# the gateway bearer and PET-1082 needs the Qwen Code bearer. The role reads those two paths and nothing
# else (environments/homelab/vault-config/otto.tf). The secret_id and every token it makes work from
# 192.168.50.182 only.
#
# ORDER: 1. Merge the PR. 2. Run the protected apply (one tap on vault-admin) so the role exists.
#        3. Run this script on the Mac, on Pedro's word (PET-511). 4. Otto runs
#        scripts/windows/vault-read.ps1 -Proof, then reruns the PET-1082 proof.
#
# Vault token: $VAULT_TOKEN, else the Keychain item $VAULT_TOKEN_KEYCHAIN_ITEM. No prompt.
#
# DELIVERY: ssh to $OTTO_SSH (default pedel@192.168.50.182) as the Windows user who owns the folder.
# The two values travel on stdin and land in $OTTO_SECRETS_DIR (default petedio/.secrets under that
# user's home) as otto.role_id and otto.secret_id. Neither is an argument or printed. The script
# checks the ssh login before it mints, so a refused ssh leaves no secret_id behind.
#
# IDEMPOTENT: when the laptop already holds files that log in, this script changes nothing. It stops
# when they do not log in. --rotate mints a new secret_id, proves it, then destroys the old one by the
# accessor it recorded.
#
#   ./scripts/seed-otto-approle.sh [--rotate]
set -euo pipefail
umask 077

ROTATE=0
for arg in "$@"; do
  case "$arg" in
    --rotate) ROTATE=1 ;;
    -h|--help) sed -n '2,25p' "$0"; exit 0 ;;
    *) printf 'unknown argument: %s (try --help)\n' "$arg" >&2; exit 2 ;;
  esac
done

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
export VAULT_ADDR="${VAULT_ADDR:-https://192.168.50.223:8200}"
export VAULT_CACERT="${VAULT_CACERT:-$REPO_ROOT/environments/homelab/vault-ca.crt}"
VAULT_TOKEN_KEYCHAIN_ITEM="${VAULT_TOKEN_KEYCHAIN_ITEM:-vault-root-token}"
OTTO_SSH="${OTTO_SSH:-pedel@192.168.50.182}"
OTTO_SECRETS_DIR="${OTTO_SECRETS_DIR:-petedio/.secrets}"
OTTO_IAC_DIR="${OTTO_IAC_DIR:-petedio/iac}"
ROLE=otto-pete-ai
ACCESSOR_FILE="${OTTO_ACCESSOR_FILE:-$HOME/.otto-secret-id-accessor}"

die()  { printf '\033[31mERROR\033[0m %s\n' "$*" >&2; exit 1; }
step() { printf '\n\033[1m==> %s\033[0m\n' "$*"; }
otto() { ssh -o BatchMode=yes -o ConnectTimeout=8 "$OTTO_SSH" "$@"; }

for t in vault jq ssh; do command -v "$t" >/dev/null || die "$t not in PATH"; done
if [ -z "${VAULT_TOKEN:-}" ] && command -v security >/dev/null; then
  VAULT_TOKEN="$(security find-generic-password -s "$VAULT_TOKEN_KEYCHAIN_ITEM" -w 2>/dev/null || true)"
  export VAULT_TOKEN
fi
[ -n "${VAULT_TOKEN:-}" ] || die "no Vault token. Export VAULT_TOKEN first."
vault token lookup >/dev/null 2>&1 || die "the Vault token does not look up. Run scripts/pet-secrets doctor."

# The proof runs on the laptop: it logs in from 192.168.50.182, the only address the role accepts.
proof() {
  otto "powershell -NoProfile -ExecutionPolicy Bypass -File \"%USERPROFILE%/$OTTO_IAC_DIR/scripts/windows/vault-read.ps1\" -Proof" 2>&1
}

destroy_accessor() {
  local err
  if err="$(vault write "auth/approle/role/$ROLE/secret-id-accessor/destroy" secret_id_accessor="$1" 2>&1 >/dev/null)"; then
    echo destroyed
  elif printf '%s' "$err" | grep -q 'failed to find accessor entry'; then
    echo absent
  else
    echo failed
  fi
}

step "Checking the role exists"
vault read -field=role_id "auth/approle/role/$ROLE/role-id" >/dev/null 2>&1 \
  || die "role $ROLE is not in Vault. Merge the PR and run the protected apply first."
POLS="$(vault read -format=json "auth/approle/role/$ROLE" | jq -r '.data.token_policies|sort|join(",")')"
[ "$POLS" = "otto-pete-ai" ] || die "role $ROLE carries policies '$POLS', want exactly otto-pete-ai"
echo "role $ROLE exists with policy otto-pete-ai"

step "Checking ssh to $OTTO_SSH and the clone it needs"
otto "powershell -NoProfile -Command \"if (Test-Path \\\"\$env:USERPROFILE/$OTTO_IAC_DIR/scripts/windows/vault-read.ps1\\\") { 'clone=ok' } else { 'clone=missing'; exit 1 }\"" \
  || die "ssh to $OTTO_SSH failed or the iac clone lacks scripts/windows/vault-read.ps1. Set OTTO_SSH, or have Otto pull main."

step "Checking what the laptop holds"
HAVE=0
if otto "powershell -NoProfile -Command \"if ((Test-Path \\\"\$env:USERPROFILE/$OTTO_SECRETS_DIR/otto.role_id\\\") -or (Test-Path \\\"\$env:USERPROFILE/$OTTO_SECRETS_DIR/otto.secret_id\\\")) { exit 0 } else { exit 1 }\"" >/dev/null 2>&1; then
  HAVE=1
  if OUT="$(proof)"; then
    printf '%s\n' "$OUT"
    if [ "$ROTATE" -eq 0 ]; then echo "The laptop already logs in as $ROLE. Nothing changed."; exit 0; fi
  else
    printf '%s\n' "$OUT"
    [ "$ROTATE" -eq 1 ] || die "the files on the laptop do not log in. Rerun with --rotate to replace them."
  fi
fi

if [ -s "$ACCESSOR_FILE" ]; then
  step "Retrying the destroy a past run left behind"
  V="$(destroy_accessor "$(cat "$ACCESSOR_FILE")")"
  echo "old accessor: $V"
  [ "$V" != failed ] || die "could not destroy the old secret_id. It stays in $ACCESSOR_FILE."
  rm -f "$ACCESSOR_FILE"
fi

step "Minting a secret_id and delivering it"
OLD_ACCESSOR=""
[ -f "$ACCESSOR_FILE.current" ] && OLD_ACCESSOR="$(cat "$ACCESSOR_FILE.current")"
RID="$(vault read -field=role_id "auth/approle/role/$ROLE/role-id")"
MINT="$(vault write -f -format=json "auth/approle/role/$ROLE/secret-id")"
SID="$(printf '%s' "$MINT" | jq -r .data.secret_id)"
NEW_ACCESSOR="$(printf '%s' "$MINT" | jq -r .data.secret_id_accessor)"
[ -n "$SID" ] && [ -n "$NEW_ACCESSOR" ] || die "Vault returned no secret_id"
printf '%s' "$NEW_ACCESSOR" > "$ACCESSOR_FILE.current"

put() { # put <file> <value-on-stdin>
  printf '%s' "$2" | otto "powershell -NoProfile -Command \"\$d=Join-Path \$env:USERPROFILE '$OTTO_SECRETS_DIR'; New-Item -ItemType Directory -Force \$d | Out-Null; \$v=[Console]::In.ReadToEnd(); [IO.File]::WriteAllText((Join-Path \$d '$1'), \$v)\""
}
put otto.role_id "$RID"   || die "writing otto.role_id failed"
put otto.secret_id "$SID" || die "writing otto.secret_id failed"
unset SID RID
echo "delivered otto.role_id and otto.secret_id to $OTTO_SSH:$OTTO_SECRETS_DIR (values not printed)"

step "Proving the login from the laptop"
if ! OUT="$(proof)"; then
  printf '%s\n' "$OUT"
  die "the proof failed. The new secret_id is on the laptop and not destroyed; accessor in $ACCESSOR_FILE.current."
fi
printf '%s\n' "$OUT"

if [ -n "$OLD_ACCESSOR" ] && [ "$OLD_ACCESSOR" != "$NEW_ACCESSOR" ]; then
  step "Destroying the previous secret_id"
  V="$(destroy_accessor "$OLD_ACCESSOR")"
  echo "previous accessor: $V"
  if [ "$V" = failed ]; then printf '%s' "$OLD_ACCESSOR" > "$ACCESSOR_FILE"; die "destroy failed. The next run retries it."; fi
fi
echo
echo "Done. Next: Otto runs vault-read.ps1 -Path kv/services/llm-gateway-coder -Field token -EnvVar LLM_GATEWAY_TOKEN, then reruns the PET-1082 proof."
