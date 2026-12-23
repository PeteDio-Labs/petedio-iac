#!/usr/bin/env bash
# deploy-barrier.sh: read barrier's secrets from Vault with YOUR Vault token and run
# services/configure-barrier.yml against barrier-225 (PET-1280).
#
#   kv/services/barrier -> muse_token, mtrace_token, grants  (written by scripts/seed-barrier.sh)
#   and the optional logins that `seed-barrier.sh add-reads` copies in
#
# Each value reaches the play as an extra var in a 0700 temp directory that the script deletes on
# exit, and never on argv. A missing value is a hard stop, because a play that ran without it
# would report a green run over work that never happened.
#
#   ./scripts/deploy-barrier.sh [extra ansible-playbook args, such as --check --diff]
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
ANSIBLE_DIR="$REPO_ROOT/ansible"

export VAULT_ADDR="${VAULT_ADDR:-https://192.168.50.223:8200}"
export VAULT_CACERT="${VAULT_CACERT:-$REPO_ROOT/environments/homelab/vault-ca.crt}"

step() { printf '\n\033[1;36m== %s ==\033[0m\n' "$*"; }
die() { printf '\033[1;31mABORT: %s\033[0m\n' "$*" >&2; exit 1; }

for t in vault jq ansible-playbook; do command -v "$t" >/dev/null || die "$t not in PATH"; done
vault token lookup >/dev/null 2>&1 || die "no usable Vault token. Log in with 'vault login' or set VAULT_TOKEN, then run again."

umask 077
TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT
printf '{}' > "$TMP/extra.json"

read_secret() { # <var name> <kv path> <field>
  local value
  value="$(vault kv get -field="$3" "$2" 2>/dev/null)" || die "$2 field $3 is unreadable. Is Vault sealed, or does your token lack read?"
  [ -n "$value" ] || die "$2 field $3 is empty."
  echo "  $1: present ($(printf '%s' "$value" | wc -c | tr -d ' ') characters)"
  VALUE="$value" jq --arg k "$1" '. + {($k): env.VALUE}' "$TMP/extra.json" > "$TMP/extra.next" && mv "$TMP/extra.next" "$TMP/extra.json"
}

step "Reading secrets from Vault"
for f in muse_token mtrace_token grants; do
  read_secret "barrier_$f" "kv/services/barrier" "$f"
done

# Optional: the logins `seed-barrier.sh add-reads` copies in. Absent leaves that service out.
FIELDS="$(vault kv get -format=json kv/services/barrier | jq -r '.data.data | keys[]')"
for f in pve_url pve_token_id pve_token_secret pve_ca_pem search_token plane_token journal_token; do
  if grep -qx "$f" <<<"$FIELDS"; then
    read_secret "barrier_$f" "kv/services/barrier" "$f"
  else
    echo "  barrier_$f: absent"
  fi
done

step "Running services/configure-barrier.yml"
cd "$ANSIBLE_DIR"
ansible-playbook playbooks/services/configure-barrier.yml -e "@$TMP/extra.json" "$@"

step "Done"
echo "  Run it again: a converged host reports changed=0."
