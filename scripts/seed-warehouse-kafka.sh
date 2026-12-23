#!/usr/bin/env bash
# seed-warehouse-kafka.sh: give Thalamus its login on the warehouse Kafka broker (CHG-0013). Pedro runs
# it on the Mac.
#
# WHAT IT WRITES
#   kv/services/llm-gateway   warehouse_kafka_password   generated here, never shown
#   warehouse-254             the SCRAM-SHA-512 credential for the Kafka user `thalamus`
#
# THE ORDER
#   1. playbook_apply of services/configure-warehouse.yml: opens the LAN listener and the ACL.
#   2. this script.
#   3. a deploy of pete-bot, which renders the login into llm-gateway's env.
# The script refuses to run out of order. A rerun reuses the stored password and sets it on the broker
# again, so it also repairs a rebuilt host. --rotate makes a new password; deploy pete-bot right after.
#
#   Vault token: $VAULT_TOKEN, else (with VAULT_ALLOW_KEYCHAIN_ROOT=1) the macOS Keychain.
#   SSH: $PVE_SSH_KEY (default ~/.ssh/id_ed25519_proxmox_pedro), root@pve03, then `pct exec 254`.
#
# Usage: ./scripts/seed-warehouse-kafka.sh [--rotate]
set -euo pipefail
umask 077

ROTATE=0
for arg in "$@"; do
  case "$arg" in
    --rotate) ROTATE=1 ;;
    -h|--help) sed -n '2,21p' "$0"; exit 0 ;;
    *) printf 'unknown argument: %s\n' "$arg" >&2; exit 2 ;;
  esac
done

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
GW_PATH="kv/services/llm-gateway"
FIELD="warehouse_kafka_password"
CT=254
PVE03="root@192.168.50.10"
PVE_SSH_KEY="${PVE_SSH_KEY:-$HOME/.ssh/id_ed25519_proxmox_pedro}"
VAULT_TOKEN_KEYCHAIN_ITEM="${VAULT_TOKEN_KEYCHAIN_ITEM:-vault-root-token}"

export VAULT_ADDR="${VAULT_ADDR:-https://192.168.50.223:8200}"
export VAULT_CACERT="${VAULT_CACERT:-$REPO_ROOT/environments/homelab/vault-ca.crt}"

step(){ printf '\n\033[1;36m== %s ==\033[0m\n' "$*"; }
die(){ printf '\033[1;31mABORT: %s\033[0m\n' "$*" >&2; exit 1; }
pve03(){ ssh -o ConnectTimeout=8 -o IdentitiesOnly=yes -i "$PVE_SSH_KEY" "$PVE03" "$@"; }

for t in vault python3 ssh; do command -v "$t" >/dev/null || die "$t not in PATH."; done
[ -f "$PVE_SSH_KEY" ] || die "No SSH key at $PVE_SSH_KEY. Set PVE_SSH_KEY to the key root@pve03 accepts."

step "Vault"
if [ -z "${VAULT_TOKEN:-}" ] && command -v security >/dev/null; then
  if [ "${VAULT_ALLOW_KEYCHAIN_ROOT:-}" = 1 ]; then
    VAULT_TOKEN="$(security find-generic-password -s "$VAULT_TOKEN_KEYCHAIN_ITEM" -w 2>/dev/null || true)"
  else
    echo "PET-1060: scripts no longer read the saved root token from the Keychain by default. Set VAULT_TOKEN to a tagged token from scripts/mint-root-change-token.sh, or set VAULT_ALLOW_KEYCHAIN_ROOT=1 for this run." >&2
  fi
fi
[ -n "${VAULT_TOKEN:-}" ] || die "no VAULT_TOKEN. Export it, then run this again."
export VAULT_TOKEN
vault token lookup >/dev/null 2>&1 || die "the Vault token is invalid, or Vault is sealed. Run scripts/pet-secrets doctor."
# The path must hold the gateway's bearer: a failed read is not proof of absence, so the script stops.
# One read of the whole path: a failed read stops here, so it can never look like an absent password
# and rotate it.
SNAPSHOT="$(vault kv get -format=json "$GW_PATH" 2>/dev/null)" || die "cannot read $GW_PATH. Run scripts/seed-llm-gateway.sh first, or check the token."
field(){ SNAPSHOT="$SNAPSHOT" python3 -c '
import json, os, sys
print((json.loads(os.environ["SNAPSHOT"])["data"]["data"] or {}).get(sys.argv[1], ""))' "$1"; }
[ -n "$(field ask_token)" ] || die "$GW_PATH has no ask_token. Run scripts/seed-llm-gateway.sh first."
echo "  $GW_PATH: ask_token present"

step "The broker"
pve03 "pct exec $CT -- /opt/kafka/bin/kafka-acls.sh --bootstrap-server 127.0.0.1:9092 --list" </dev/null \
  | grep -q 'principal=User:thalamus,' \
  || die "the broker on $CT has no ACL for thalamus. Apply services/configure-warehouse.yml first."
echo "  ACL for thalamus: present"

step "The password"
PW=""
if [ "$ROTATE" = 0 ]; then
  PW="$(field "$FIELD")"
fi
if [ -z "$PW" ]; then
  PW="$(python3 -c 'import secrets, string; print("".join(secrets.choice(string.ascii_letters + string.digits) for _ in range(40)))')"
  # The JSON goes to patch on stdin, so the value never reaches argv. Patch keeps the other fields.
  PW="$PW" python3 -c 'import json, os; print(json.dumps({"warehouse_kafka_password": os.environ["PW"]}))' \
    | vault kv patch "$GW_PATH" - >/dev/null || die "vault kv patch failed for $GW_PATH."
  [ "$(vault kv get -field="$FIELD" "$GW_PATH")" = "$PW" ] || die "the read-back of $FIELD does not match the write."
  vault kv get -field=ask_token "$GW_PATH" >/dev/null || die "ask_token is gone from $GW_PATH after the patch."
  echo "  generated, written and read back (${#PW} characters)"
else
  echo "  reusing the stored one (${#PW} characters)"
fi

step "The broker credential"
# The password travels on stdin into a root-only file on 254, which the trap removes. It is in no argv.
printf 'SCRAM-SHA-512=password=%s\n' "$PW" | pve03 "pct exec $CT -- bash -c 'umask 077; f=\$(mktemp); trap \"rm -f \$f\" EXIT; cat >\$f; /opt/kafka/bin/kafka-configs.sh --bootstrap-server 127.0.0.1:9092 --alter --add-config-file \$f --entity-type users --entity-name thalamus'" \
  || die "kafka-configs failed on $CT. Rerun this script."
unset PW SNAPSHOT
pve03 "pct exec $CT -- /opt/kafka/bin/kafka-configs.sh --bootstrap-server 127.0.0.1:9092 --describe --entity-type users --entity-name thalamus" </dev/null \
  | grep -q 'SCRAM-SHA-512=iterations' || die "the broker does not list a SCRAM credential for thalamus."
echo "  thalamus: SCRAM-SHA-512 credential present"

step "Done"
echo "  Next: deploy pete-bot (run its deploy workflow, or scripts/deploy-pete-bot.sh)."
echo "  Proof: lab_probe warehouse shows llm_calls_rows above 0 after a model call."
