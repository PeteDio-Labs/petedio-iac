#!/usr/bin/env bash
# deploy-hippocampus.sh: read hippocampus's secrets from Vault with YOUR Vault token and run
# services/configure-hippocampus.yml against hippocampus-253 (PET-1152).
#
#   kv/services/hippocampus -> fields `token_claude` and `token_tidy` (and optionally `token_search`, `token_desk`, `token_codex`, `token_qwen_code`, `token_muse`, `token_wake`)
#
# Each value reaches the play as an extra var in a 0700 temp directory that the script deletes on
# exit, and never on argv. A missing value is a hard stop, because a play that ran without it
# would report a green run over work that never happened.
#
#   ./scripts/deploy-hippocampus.sh [extra ansible-playbook args, such as --check --diff]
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
read_secret hippocampus_token_claude "kv/services/hippocampus" token_claude
read_secret hippocampus_token_tidy "kv/services/hippocampus" token_tidy
# Optional: Recall's read-only caller. Absent until seed-hippocampus-vault.sh add-search has run.
if vault kv get -field=token_search kv/services/hippocampus >/dev/null 2>&1; then
  read_secret hippocampus_token_search "kv/services/hippocampus" token_search
else
  echo "  hippocampus_token_search: absent, so Recall's caller is not rendered"
fi

# Optional (CHG-0024): the merge desk, Codex and Qwen Code. Absent until seed-hippocampus-vault.sh add-callers has run.
for pair in "desk:token_desk" "codex:token_codex" "qwen_code:token_qwen_code" "muse:token_muse" "wake:token_wake"; do
  if vault kv get -field="${pair#*:}" kv/services/hippocampus >/dev/null 2>&1; then
    read_secret "hippocampus_token_${pair%%:*}" "kv/services/hippocampus" "${pair#*:}"
  else
    echo "  hippocampus_token_${pair%%:*}: absent, so that caller is not rendered"
  fi
done

step "Running services/configure-hippocampus.yml"
cd "$ANSIBLE_DIR"
ansible-playbook playbooks/services/configure-hippocampus.yml -e "@$TMP/extra.json" "$@"

step "Done"
echo "  Run it again: a converged host reports changed=0."
